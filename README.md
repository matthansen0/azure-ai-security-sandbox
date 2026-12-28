# Azure AI Security Sandbox

Security-focused reference architecture for an Azure OpenAI RAG application. It deploys Azure Front Door with WAF, API Management, Container Apps, Azure AI Search, Azure AI Foundry, and managed identities with least-privilege RBAC.

![Azure AI Security Sandbox: WAF-inspected RAG, authenticated agent requests, and dedicated public sample citation stores](docs/architecture/architecture.png)

Explore the [interactive architecture diagram](https://matthansen0.github.io/azure-ai-security-sandbox/),
download the [diagram as SVG](docs/architecture/azure-ai-security-sandbox.svg), or read
[how the architecture works](HOW_IT_WORKS.md).

## Deploy

Prerequisites:

- Azure subscription with permission to create resources and role assignments
- [Azure Developer CLI (`azd`)](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
- Azure CLI

```bash
git clone --recurse-submodules https://github.com/matthansen0/azure-ai-security-sandbox.git
cd azure-ai-security-sandbox
az login
azd auth login
azd up
```

Blob Storage uses a private endpoint. The postprovision hook indexes the sample
documents and runs a managed-identity Container Apps job to upload the same
files so citation links can open. Only the dedicated `sample-citations` Blob
container and Search index are used by the anonymous RAG app. Treat everything
in those two stores as public demo data; the private endpoint is not document
authorization. After a successful upload, the job retires
files that this hook previously published and the current corpus omits.
It leaves untracked files alone. App-only deploys do not change the corpus.
If a filename already exists as an untracked blob, the hook stops before
indexing. Search refreshes also reject untracked sections with the same
filename or replacement key. On an upgrade, explicitly adopt verified
[legacy sample blobs](docs/troubleshooting.md#adopt-existing-sample-blobs)
and [legacy Search sections](docs/troubleshooting.md#adopt-existing-search-sections),
or move the conflicting records before retrying. Upgrades leave the old
`documents` container and index in place without copying content into the
sample stores.
This adds a virtual network, private DNS and a private endpoint to the deployment.

Existing deployments with an Azure-managed Container Apps network need a new
environment: Azure does not allow changing that network to VNet integration
in place. Before changing Storage, the preprovision hook verifies that the
exact Container Apps environment targeted by Bicep, if present, uses the
expected subnet. Use a current Bicep CLI and `jq` for this check.
Plan migration and retain the old environment until verified.

The agent API is exposed through APIM using subscription keys. APIM uses a
separate generated secret to reach the agent; this is not per-user Entra
authentication. The agent's direct health endpoint remains anonymous.

## Parameters

Set parameters before deployment with `azd env set <NAME> <VALUE>`.

| Parameter | Default | Values |
|---|---|---|
| `AZURE_LOCATION` | Required | `eastus`, `eastus2`, `canadaeast`, `japaneast`, `australiaeast` |
| `APIM_SKU` | `BasicV2` | `BasicV2`, `StandardV2` |
| `WAF_MODE` | `Detection` | `Detection`, `Prevention` |
| `SKIP_PREFLIGHT` | `false` | `true`, `false` |

## Tear Down

```bash
azd down --force --purge
```

## Documentation

- [Architecture and security controls](HOW_IT_WORKS.md)
- [Hands-on lab guides](docs/labs/README.md)
- [Responsible AI mapping](docs/responsible-ai.md)
- [Troubleshooting and operations](docs/troubleshooting.md)
- [Defender for AI status](docs/issues/defender-for-ai.md)
- [License](LICENSE)
