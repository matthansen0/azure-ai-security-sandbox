# Troubleshooting and Operations

## Validation and CI

The [CI workflow](../.github/workflows/ci.yml) compiles Bicep, checks shell syntax, tests regional preflight behavior, and runs the IT Admin Agent test suite on pull requests and pushes to `main`. The `azd up` preprovision hook also runs the preflight and agent tests.

Run the offline checks manually:

```bash
python3 -m venv .venv-tests
./.venv-tests/bin/pip install -q pytest pytest-asyncio httpx -r ./agents/it-admin/requirements.txt -r ./app/citation-uploader/requirements.txt
cd agents/it-admin
../../.venv-tests/bin/python -m pytest tests/ -v --tb=short
cd ../..
./.venv-tests/bin/python -m pytest scripts/tests/test_citation_upload.py -q
bash scripts/tests/preflight-check.test.sh
(for file in scripts/*.sh scripts/tests/*.sh; do bash -n "$file" || exit 1; done)
az bicep build --file infra/main.bicep --outfile /tmp/azure-ai-security-sandbox-main.json
```

The agent test suite is in `agents/it-admin/tests/`: `test_api.py` covers API behavior, `test_tools.py` covers tool behavior, and `conftest.py` supplies shared fixtures.

After deployment, run `bash scripts/validate.sh` for end-to-end lab validation,
including opening a PDF cited in the answer. The postprovision hook stages
the sample files and runs a read-only destination check from the Container Apps
VNet. Only after that check succeeds does it index the files in Search and run
the same image to publish them to private Blob Storage. Every staged file
must have acknowledged Search sections before upload starts. Rerun
`azd hooks run postprovision` after fixing a failed check, ingestion, or upload.

### Upgrade the public sample stores

On an existing VNet-integrated environment, run `azd provision -e <environment>`
to configure the dedicated `sample-citations` Blob container and Search index,
then `azd deploy -e <environment>` to restore the application images. The hook
rebuilds the sample corpus from the checkout. It neither imports nor deletes
anything from the old `documents` container or index. Keep manual files in
`documents` or another private store, never in `sample-citations`: the RAG app
serves sample files anonymously, even if they aren't indexed.

Incremental provisioning does not remove older RBAC assignments. If upgrading,
review the old account-scoped Blob role for the RAG and citation publisher
identities and the old `documents` index role for the publisher. Remove obsolete
assignments only after verifying the new scoped roles and any other consumers.

### Refresh or retire a citation document

1. Change the reference corpus and run `azd hooks run postprovision -e <environment>`.
   The corpus must still contain at least one file. `azd deploy` does not
   index, upload, or retire documents.
2. After indexing and uploading all current files, the job removes Search
   sections marked as published by the hook for omitted files, even if no
   corresponding blob exists. It then deletes omitted, hook-owned blobs only
   if their ETags have not changed and no retained Search section references
   them by Blob URL or citation filename. On a conflict, review the listed
   Search sections and correct their references before retrying. The job
   does not delete those sections or blobs.
   A rename is a new file plus retirement of the previous filename.
3. Verify Search no longer returns the old file and its content URL no
   longer opens. Run the validator to check that current citations open.

Files already missing from the checkout cannot be adopted. If you need to
retire those legacy samples, verify their ownership, then remove only their
exact Search keys and blob using private network access. Untracked files
outside the corpus are left alone.

Search and Blob updates are not atomic. Avoid serving traffic or writing
documents manually during publication. If upload or retirement fails, keep
the same desired corpus and rerun the hook. Blob soft-delete retains deleted
data per the account retention policy; this is not permanent erasure.

### Adopt existing sample blobs

If the destination check fails, use the execution name printed by the hook
to find the conflicting filenames in the job's console logs. The failed
check does not change Search or Blob. For each untracked collision:

1. From a workstation with private Blob access, sign in with a Microsoft
   Entra identity that can edit metadata on the `sample-citations` container.
2. Confirm the exact blob is a public sandbox sample that you want the hook
   to manage. Otherwise preserve it under a different name, or choose a
   different corpus filename. Do not adopt an unrelated file.
3. In the Azure portal, open that blob's **Metadata** and add
   `sandbox_citation_adopt` with the value `v1`, preserving any other
   metadata. Repeat only for the verified legacy files, then rerun the hook.
   If working outside the private network, use a workstation that can reach
   the endpoint rather than enabling public access.

A successful upload consumes this opt-in by replacing the uploaded blob's
metadata with the publication marker. An opted-in blob that isn't in the
corpus is not adopted or retired. During upload, new names are create-only
and existing names are replaced only if their ETag still matches the job's
read. Don't edit the corpus container during publication: a change after
the destination check can still cause a later upload to fail after Search
has been indexed.

### Adopt existing Search sections

Search refresh checks every existing section with the same filename, and
looks up the exact replacement keys before uploading each batch. It accepts
only sections marked for the same file in this storage account. An unrelated
section can also collide by key even when its filename differs. Preserve it
under a different key or change the corpus filename; do not adopt it.

For verified legacy samples, use Search Explorer to list the exact section
IDs, `sourcefile`, and `storageUrl`. Confirm which sections belong to the
sample and which should stay untouched. With a principal that can write to
the `sample-citations` index, send a [Search document merge](https://learn.microsoft.com/azure/search/search-howto-reindex#update-content)
for each verified key, setting `storageUrl` to the exact URL shown in the
hook error, including `#sandbox-citations-adopt-v1`. For example:

```json
{
  "value": [
    {
      "@search.action": "merge",
      "id": "<verified-section-id>",
      "storageUrl": "https://<account>.blob.core.windows.net/sample-citations/<encoded-filename>#sandbox-citations-adopt-v1"
    }
  ]
}
```

Use `merge` rather than `upload` to keep the other fields of the legacy
section intact. Then rerun the hook. Refreshed sections receive the
publication marker and verified stale sections are removed. Blob adoption
does not adopt Search sections. Azure AI Search cannot condition document
writes on the ownership check, so do not run another index writer during
publication. A collision leaves the conflicting section unchanged, but
earlier files or batches may already have refreshed.

### Recover an interrupted publication

The upload job build accepts `PIP_INDEX_URL` for an approved HTTPS package
index; credentials, query strings, and fragments are not supported in that
build argument. The job image contains the sample files. The deployment
principal needs ACR image deletion permission: the hook deletes the exact
image manifest once no execution can still be using it. If a run is
interrupted or the execution status cannot be confirmed, confirm no running
execution references the logged image before deleting that manifest from
the registry. Do not retag these transient images or delete the repository.

The hook acquires an infinite lease on the `sample-citations` container through the
Storage management API before checking destinations and holds it until all
started job executions have confirmed terminal states. This serializes
cooperating hook runs on different machines; manual writes and older hooks do
not honor the lease. Status reads are retried up to three consecutive
attempts within the polling window. A stopped process, ambiguous job start,
or unconfirmed final status can leave the lease held.
Before recovering it, coordinate with other deployers to ensure no hook is
running and verify every citation upload job execution is terminal. Otherwise,
breaking the lease can allow an old upload to overwrite a newer publication.
Then break the lease for the exact target environment:

```bash
SUBSCRIPTION="$(azd env get-value AZURE_SUBSCRIPTION_ID)"
GROUP="$(azd env get-value RESOURCE_GROUP_NAME)"
STORAGE="$(azd env get-value AZURE_STORAGE_ACCOUNT)"
CONTAINER="$(azd env get-value AZURE_STORAGE_CONTAINER)"
az rest --subscription "$SUBSCRIPTION" --method post \
  --uri "https://management.azure.com/subscriptions/$SUBSCRIPTION/resourceGroups/$GROUP/providers/Microsoft.Storage/storageAccounts/$STORAGE/blobServices/default/containers/$CONTAINER/lease?api-version=2023-05-01" \
  --body '{"action":"Break","breakPeriod":0}'
```

Breaking a lease also permits container deletion. The deployment principal
needs permission to manage container leases. Until recovery, subsequent hooks
fail rather than publish concurrently.

## Other azd Commands

```bash
azd provision
azd deploy
azd env list
azd monitor
```

## Defender Plans

Defender enablement is not part of `azd up`. The add-on makes subscription-wide billing and coverage changes, so use it only with approval for the target subscription.

```bash
./scripts/enable-defender.sh --confirm
./scripts/disable-defender.sh --confirm
```

The add-on enables plans for Containers, APIs, Storage, and Cosmos DB, and applies Storage malware scanning and sensitive-data discovery settings to the sandbox account. It writes rollback state under `.defender/`.

Defender for AI availability and plan names vary by subscription. Inspect available plans, then configure an appropriate `additionalPricingPlanNames` value in `infra/addons/defender/main.bicep`. See [Defender for AI status](issues/defender-for-ai.md).

## Bicep Tooling in Codespaces

If Bicep has no validation or provisioning reports that Bicep is unavailable:

1. Confirm the `ms-azuretools.vscode-bicep` extension is installed.
2. Rebuild the Codespace to reinstall extensions.
3. Run `az bicep install --upgrade`.

## Soft-Deleted Azure OpenAI

Azure OpenAI soft-deletes resources for 90 days. When redeploying the same environment, restore it:

```bash
azd env set restoreSoftDeletedOpenAi true
azd up
```

Or purge the matching resource before redeploying:

```bash
az cognitiveservices account list-deleted
az cognitiveservices account purge --name <name> --resource-group <rg> --location <location>
azd up
```

## Soft-Deleted API Management

API Management retains deleted services for 48 hours. Purge the matching service before using its name again:

```bash
az apim deletedservice list --subscription <subscription-id>
az apim deletedservice purge --service-name <name> --location <location>
azd up
```

## Container App Image Manifest Not Found

`MANIFEST_UNKNOWN` during provisioning can occur when `azd` sets an image tag before ACR receives it. The Bicep modules provision Container Apps from a public placeholder image, and `azd deploy` then pushes and applies the real images. Ensure the current modules do not consume `SERVICE_BACKEND_IMAGE_NAME` or `SERVICE_AGENT_IMAGE_NAME` during provisioning.