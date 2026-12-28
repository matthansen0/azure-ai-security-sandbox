import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


MODULE_PATH = Path(__file__).resolve().parents[2] / "app" / "citation-uploader" / "upload.py"
sys.path.insert(0, str(MODULE_PATH.parent))
spec = importlib.util.spec_from_file_location("citation_upload", MODULE_PATH)
upload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upload)

RUNNER_PATH = Path(__file__).resolve().parents[1] / "run-citation-upload.py"
runner_spec = importlib.util.spec_from_file_location("citation_upload_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(runner_spec)
runner_spec.loader.exec_module(runner)

SEARCH_PATH = RUNNER_PATH.with_name("prepdocs-search-only.py")
search_spec = importlib.util.spec_from_file_location("citation_search", SEARCH_PATH)
search = importlib.util.module_from_spec(search_spec)
search_spec.loader.exec_module(search)

CITATION_DESTINATION = {
    "AZURE_STORAGE_BLOB_ENDPOINT": "https://storage.blob.core.windows.net/",
    "AZURE_STORAGE_CONTAINER": "sample-citations",
    "AZURE_SEARCH_ENDPOINT": "https://search.search.windows.net",
    "AZURE_SEARCH_INDEX": "sample-citations",
}


def test_document_files_skip_hidden_and_checksum_files(tmp_path):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    (tmp_path / "policy.pdf.md5").write_text("checksum")
    (tmp_path / ".hidden").write_text("hidden")
    assert [path.name for path in upload.document_files(tmp_path)] == ["policy.pdf"]


def test_duplicate_basenames_are_rejected(tmp_path):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    (tmp_path / "one" / "policy.pdf").write_bytes(b"one")
    (tmp_path / "two" / "policy.pdf").write_bytes(b"two")
    with pytest.raises(ValueError, match="Duplicate document name"):
        upload.document_files(tmp_path)


def test_empty_directory_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="No documents"):
        upload.document_files(tmp_path)


@pytest.fixture
def uploader_clients(monkeypatch):
    monkeypatch.setenv("AZURE_CLIENT_ID", "identity-client-id")
    monkeypatch.setenv("AZURE_STORAGE_BLOB_ENDPOINT", "https://example.blob.core.windows.net")
    monkeypatch.setenv("AZURE_STORAGE_CONTAINER", "sample-citations")
    monkeypatch.setenv("AZURE_SEARCH_ENDPOINT", "https://example.search.windows.net")
    monkeypatch.setenv("AZURE_SEARCH_INDEX", "sample-citations")
    credential = MagicMock()
    service = MagicMock()
    search = MagicMock()
    monkeypatch.setattr(upload, "ManagedIdentityCredential", credential)
    monkeypatch.setattr(upload, "BlobServiceClient", service)
    monkeypatch.setattr(upload, "SearchClient", search)
    container = service.return_value.__enter__.return_value.get_container_client.return_value
    container.container_name = "sample-citations"
    missing = upload.ResourceNotFoundError("missing blob")
    missing.error_code = "BlobNotFound"
    container.get_blob_client.return_value.get_blob_properties.side_effect = missing
    search_client = search.return_value.__enter__.return_value
    search_client.search.return_value.get_count.return_value = 0
    return credential, container, search_client


def test_upload_uses_managed_identity_and_document_container(tmp_path, uploader_clients):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    credential, container, _ = uploader_clients
    content = []
    container.upload_blob.side_effect = lambda **kwargs: content.append(kwargs["data"].read())

    upload.main(tmp_path)

    credential.assert_called_once_with(client_id="identity-client-id")
    kwargs = container.upload_blob.call_args.kwargs
    assert kwargs["name"] == "policy.pdf"
    assert content == [b"%PDF"]
    assert kwargs["overwrite"] is False
    assert kwargs["content_settings"].content_type == "application/pdf"
    assert kwargs["metadata"] == {"sandbox_citation_publisher": "v1"}


@pytest.mark.parametrize("check_only", [True, False])
def test_untracked_blob_collision_aborts_before_writing(tmp_path, uploader_clients, check_only):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    _, container, search_client = uploader_clients
    properties = container.get_blob_client.return_value.get_blob_properties
    properties.side_effect = None
    properties.return_value = SimpleNamespace(metadata={}, etag="manual")

    with pytest.raises(RuntimeError, match="Untracked Blob name collision: policy.pdf"):
        upload.main(tmp_path, check_only=check_only)

    container.upload_blob.assert_not_called()
    container.delete_blob.assert_not_called()
    search_client.search.assert_not_called()


def test_explicit_adoption_checks_without_writing_then_replaces_conditionally(tmp_path, uploader_clients):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    _, container, search_client = uploader_clients
    properties = container.get_blob_client.return_value.get_blob_properties
    properties.side_effect = None
    properties.return_value = SimpleNamespace(metadata={"sandbox_citation_adopt": "v1"}, etag="legacy")

    upload.main(tmp_path, check_only=True)
    container.upload_blob.assert_not_called()
    search_client.search.assert_not_called()

    upload.main(tmp_path)
    kwargs = container.upload_blob.call_args.kwargs
    assert kwargs["overwrite"] is True
    assert kwargs["etag"] == "legacy"
    assert kwargs["match_condition"] == upload.MatchConditions.IfNotModified
    assert kwargs["metadata"] == {"sandbox_citation_publisher": "v1"}


@pytest.mark.parametrize("search_write_succeeds", [True, False])
def test_retirement_only_targets_owned_files_after_publication(tmp_path, uploader_clients, search_write_succeeds):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    _, container, search_client = uploader_clients
    retired = "Old's Plan.pdf"
    owner = {"sandbox_citation_publisher": "v1"}
    container.list_blobs.return_value = [
        SimpleNamespace(name="policy.pdf", metadata=owner, etag="current"),
        SimpleNamespace(name="manual.pdf", metadata={}, etag="untracked"),
        SimpleNamespace(name=retired, metadata=owner, etag="prior-publication"),
    ]
    sections = MagicMock()
    def section(key, filename, container_name="sample-citations"):
        return {
            "id": key,
            "sourcefile": filename,
            "storageUrl": upload.published_blob_url("https://example.blob.core.windows.net", container_name, filename),
        }

    sections.__iter__.return_value = iter([
        section("published-section", retired),
        section("orphaned-section", "interrupted.pdf"),
        section("still-current", "policy.pdf"),
        section("other-container", retired, "documents"),
    ])
    sections.get_count.return_value = 4
    search_client.search.return_value = sections

    def delete_sections(batch):
        container.upload_blob.assert_called_once()
        container.delete_blob.assert_not_called()
        return [SimpleNamespace(key=doc["id"], succeeded=search_write_succeeds, error_message="write failed")
                for doc in batch]

    search_client.delete_documents.side_effect = delete_sections
    if search_write_succeeds:
        upload.main(tmp_path)
        container.delete_blob.assert_called_once_with(
            retired, etag="prior-publication", match_condition=upload.MatchConditions.IfNotModified,
        )
    else:
        with pytest.raises(RuntimeError, match="Search delete failed"):
            upload.main(tmp_path)
        container.delete_blob.assert_not_called()
    search_client.search.assert_called_once()
    search_client.delete_documents.assert_called_once_with([{"id": "orphaned-section"}, {"id": "published-section"}])


def test_failed_blob_upload_does_not_start_retirement(tmp_path, uploader_clients):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    _, container, search_client = uploader_clients
    container.upload_blob.side_effect = RuntimeError("upload failed")

    with pytest.raises(RuntimeError, match="upload failed"):
        upload.main(tmp_path)

    container.list_blobs.assert_not_called()
    search_client.search.assert_not_called()
    container.delete_blob.assert_not_called()


@pytest.mark.parametrize("reference", [
    {"sourcefile": "other.pdf", "storageUrl": "https://example.blob.core.windows.net/sample-citations/old%20plan.pdf?versionid=1#page=1"},
    {"sourcepage": "old plan.pdf#page=2"},
])
def test_retirement_preserves_blobs_referenced_by_retained_search_sections(tmp_path, uploader_clients, reference):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    _, container, search_client = uploader_clients
    name = "old plan.pdf"
    container.list_blobs.return_value = [
        SimpleNamespace(name=name, metadata={"sandbox_citation_publisher": "v1"}, etag="prior-publication"),
    ]
    sections = search_client.search.return_value
    sections.__iter__.return_value = iter([
        {
            "id": "published",
            "sourcefile": name,
            "storageUrl": upload.published_blob_url("https://example.blob.core.windows.net", "sample-citations", name),
        },
        {"id": "retained", **reference},
    ])
    sections.get_count.return_value = 2

    with pytest.raises(RuntimeError, match="retained: old plan.pdf"):
        upload.main(tmp_path)

    search_client.delete_documents.assert_not_called()
    container.delete_blob.assert_not_called()


@pytest.fixture
def citation_source(tmp_path, monkeypatch):
    source = tmp_path / "upstream" / "data"
    source.mkdir(parents=True)
    (source / "policy.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    for key, value in {
        "AZURE_SUBSCRIPTION_ID": "deployment-subscription",
        "RESOURCE_GROUP_NAME": "resource-group",
        "AZURE_CONTAINER_REGISTRY_NAME": "registry",
        "AZURE_CONTAINER_REGISTRY_ENDPOINT": "registry.example",
        "CITATION_UPLOAD_JOB_NAME": "citation-job",
        "AZURE_STORAGE_ACCOUNT": "storage",
        **CITATION_DESTINATION,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    return source


@pytest.mark.parametrize("invalid_input", ["empty", "duplicate"])
def test_invalid_corpus_does_not_start_ingestion(citation_source, monkeypatch, invalid_input):
    if invalid_input == "empty":
        (citation_source / "policy.pdf").unlink()
    else:
        (citation_source / "nested").mkdir()
        (citation_source / "nested" / "policy.pdf").write_bytes(b"duplicate")
    run = MagicMock()
    monkeypatch.setattr(runner.subprocess, "run", run)
    with pytest.raises(ValueError, match="No documents|Duplicate document"):
        runner.main()
    run.assert_not_called()


@pytest.mark.parametrize(("status_reads", "error", "terminal", "expected_steps", "mismatch"), [
    (["Failed"], "destination check failed: execution-1", True, ["preflight"], None),
    (["Succeeded"], "non-zero exit status", True, ["preflight", "index"], None),
    (["Succeeded", "Unknown", "Failed"], "upload failed: execution-2", True, ["preflight", "index", "upload"], None),
    (["Running after retry", "Succeeded", "Succeeded"], None, True, ["preflight", "index", "upload"], None),
    (["Succeeded", "error", "error", "Unknown", "timeout", "Succeeded"], None, True, ["preflight", "index", "upload"], None),
    (["Succeeded", "error", "error", "error"], "after 3 attempts: execution-2", False, ["preflight", "index", "upload"], None),
    ([], "AZURE_STORAGE_BLOB_ENDPOINT does not match", True, [], "AZURE_STORAGE_BLOB_ENDPOINT"),
    ([], "AZURE_SEARCH_ENDPOINT does not match", True, [], "AZURE_SEARCH_ENDPOINT"),
])
def test_publication_checks_destinations_before_indexing(citation_source, monkeypatch, status_reads, error,
                                                        terminal, expected_steps, mismatch):
    (citation_source / "policy.pdf.md5").write_text("source checksum")
    (citation_source / ".local-notes").write_text("not for publication")
    statuses = iter(status_reads)
    built_image = None
    deleted_images = []
    lease_actions = []
    steps = []
    executions = 0
    elapsed = 0
    fail_ingestion = expected_steps == ["preflight", "index"]
    job_env = [
        {"name": "AZURE_CLIENT_ID", "value": "identity"},
        *({"name": name, "value": value} for name, value in CITATION_DESTINATION.items()),
    ]
    if mismatch:
        monkeypatch.setenv(mismatch, "https://wrong.example")

    def run(command, **kwargs):
        nonlocal built_image, executions, elapsed
        if command[0].endswith("/.venv/bin/python"):
            steps.append("index")
            staged = Path(command[-2])
            assert [path.name for path in staged.iterdir()] == ["policy.pdf"]
            if fail_ingestion:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command[0] == "az"
        assert command[command.index("--subscription") + 1] == "deployment-subscription"
        if "rest" in command:
            assert "/containers/sample-citations/lease?" in command[command.index("--uri") + 1]
            body = json.loads(command[command.index("--body") + 1])
            lease_actions.append(body["action"])
            if body["action"] == "Acquire":
                return subprocess.CompletedProcess(command, 0, json.dumps({"leaseId": body["proposedLeaseId"]}), "")
            return subprocess.CompletedProcess(command, 0, "{}", "")
        if "build" in command:
            built_image = command[command.index("--image") + 1]
            staged = kwargs["cwd"] / "documents"
            assert [path.name for path in staged.iterdir()] == ["policy.pdf"]
            assert (staged / "policy.pdf").read_bytes() == b"%PDF"
        if "start" in command:
            template = json.loads(Path(command[command.index("--yaml") + 1]).read_text())
            assert template["containers"][0]["env"] == job_env
            assert template["containers"][0]["image"].startswith("registry.example/citation-uploader:")
            assert template["containers"][0]["command"] == ["python", "/app/upload.py"]
            executions += 1
            if executions == 1:
                assert template["containers"][0]["args"] == ["/documents", "--check"]
                steps.append("preflight")
            else:
                assert template["containers"][0]["args"] == ["/documents"]
                steps.append("upload")
            return subprocess.CompletedProcess(command, 0, f"execution-{executions}\n", "")
        if "show" in command and "execution" not in command:
            settings = {"timeout": 1800, "retries": 2, "template": {
                "containers": [{"name": "citations", "image": "placeholder", "env": job_env}],
            }}
            return subprocess.CompletedProcess(command, 0, json.dumps(settings), "")
        if "show" in command:
            assert not deleted_images
            assert lease_actions == ["Acquire"]
            status = next(statuses)
            if status == "error":
                return subprocess.CompletedProcess(command, 1, "", "temporary service error")
            if status == "timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            if status == "Running after retry":
                elapsed += 2200
                status = "Running"
            return subprocess.CompletedProcess(command, 0, f"{status}\n", "")
        if "delete" in command:
            deleted_images.append(command[command.index("--image") + 1])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    monkeypatch.setattr(runner.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    if fail_ingestion:
        with pytest.raises(subprocess.CalledProcessError, match=error):
            runner.main()
    elif error:
        with pytest.raises(RuntimeError, match=error):
            runner.main()
    else:
        runner.main()
    assert built_image is not None
    assert steps == expected_steps
    assert deleted_images == ([built_image] if terminal else [])
    assert lease_actions == (["Acquire", "Release"] if terminal else ["Acquire"])


def test_ambiguous_job_start_retains_lease(citation_source, monkeypatch):
    actions = []

    def request(self, body):
        actions.append(body["action"])
        return json.dumps({"leaseId": self.lease_id})

    def az_output(subscription, arguments):
        if "start" in arguments:
            raise RuntimeError("job start outcome unknown")
        return json.dumps({"timeout": 1800, "retries": 2, "template": {"containers": [{
            "name": "citations",
            "image": "placeholder",
            "env": [{"name": name, "value": value} for name, value in CITATION_DESTINATION.items()],
        }]}})

    monkeypatch.setattr(runner.PublicationLease, "request", request)
    monkeypatch.setattr(runner, "az_output", az_output)
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="job start outcome unknown"):
        runner.main()
    assert actions == ["Acquire"]


def test_lease_is_retained_when_job_start_is_ambiguous(monkeypatch):
    actions = []

    def request(self, body):
        actions.append(body["action"])
        return json.dumps({"leaseId": self.lease_id})

    monkeypatch.setattr(runner.PublicationLease, "request", request)
    with pytest.raises(RuntimeError, match="unknown outcome"):
        with runner.PublicationLease("subscription", "group", "storage", "sample-citations") as lease:
            lease.safe_to_release = False
            raise RuntimeError("unknown outcome")
    assert actions == ["Acquire"]


def test_lease_is_released_when_no_job_can_be_running(monkeypatch):
    actions = []

    def request(self, body):
        actions.append(body["action"])
        return json.dumps({"leaseId": self.lease_id})

    monkeypatch.setattr(runner.PublicationLease, "request", request)
    with pytest.raises(RuntimeError, match="index failed"):
        with runner.PublicationLease("subscription", "group", "storage", "sample-citations"):
            raise RuntimeError("index failed")
    assert actions == ["Acquire", "Release"]


def test_lease_conflict_stops_before_ingestion(citation_source, monkeypatch):
    def conflict(self, body):
        raise RuntimeError("lease already held")

    run = MagicMock()
    monkeypatch.setattr(runner.PublicationLease, "request", conflict)
    monkeypatch.setattr(runner.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="lease already held"):
        runner.main()
    run.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("upload_succeeds", [True, False])
async def test_search_prunes_only_stale_sections_after_verified_upload(upload_succeeds):
    filename = "Plan's policy.pdf"
    url = search.published_blob_url("https://storage.example", "documents", filename)
    published = {"sourcefile": filename, "storageUrl": url}
    adopted = {"sourcefile": filename, "storageUrl": search.adoption_url(url)}
    existing = MagicMock()
    existing.__aiter__.return_value = [{"id": "page-0", **published}, {"id": "old-page", **adopted}]
    existing.get_count = AsyncMock(return_value=2)
    client = AsyncMock()
    client.search.return_value = existing
    client.get_document.return_value = adopted
    client.delete_documents.return_value = [SimpleNamespace(key="old-page", succeeded=True)]

    async def replace():
        client.delete_documents.assert_not_called()
        results = [SimpleNamespace(key="page-0", succeeded=upload_succeeds, error_message="write failed")]
        search.verify_results("upload", {"page-0"}, results)
        return {"page-0"}

    if upload_succeeds:
        await search.refresh_document(client, filename, url, replace)
        client.delete_documents.assert_awaited_once_with([{"id": "old-page"}])
    else:
        with pytest.raises(RuntimeError, match="write failed"):
            await search.refresh_document(client, filename, url, replace)
        client.delete_documents.assert_not_called()
    assert client.search.call_args.kwargs["filter"] == "sourcefile eq 'Plan''s policy.pdf'"


@pytest.mark.asyncio
@pytest.mark.parametrize("other_url", [None, "https://manual.example/policy.pdf"])
async def test_same_name_search_collision_blocks_refresh_before_writing(other_url):
    url = search.published_blob_url("https://storage.example", "documents", "policy.pdf")
    existing = MagicMock()
    existing.__aiter__.return_value = [
        {"id": "other-source-key", "sourcefile": "policy.pdf", "storageUrl": other_url},
    ]
    client = AsyncMock(search=AsyncMock(return_value=existing))
    write = AsyncMock(return_value={"page-0"})
    with pytest.raises(RuntimeError, match="Untracked Search section other-source-key"):
        await search.refresh_document(client, "policy.pdf", url, write)
    write.assert_not_called()
    client.delete_documents.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_does_not_delete_stale_key_now_owned_by_another_source():
    url = search.published_blob_url("https://storage.example", "documents", "policy.pdf")
    existing = MagicMock()
    existing.__aiter__.return_value = [{"id": "stale", "sourcefile": "policy.pdf", "storageUrl": url}]
    existing.get_count = AsyncMock(return_value=1)
    client = AsyncMock(search=AsyncMock(return_value=existing))
    client.get_document.return_value = {"sourcefile": "manual.pdf"}

    with pytest.raises(RuntimeError, match="Untracked Search section stale"):
        await search.refresh_document(client, "policy.pdf", url, AsyncMock(return_value={"new-page"}))
    client.delete_documents.assert_not_called()


@pytest.mark.asyncio
async def test_incomplete_search_enumeration_does_not_change_index():
    url = search.published_blob_url("https://storage.example", "documents", "policy.pdf")
    existing = MagicMock()
    existing.__aiter__.return_value = [{"id": "page-0", "sourcefile": "policy.pdf", "storageUrl": url}]
    existing.get_count = AsyncMock(return_value=2)
    client = AsyncMock(search=AsyncMock(return_value=existing))
    write = AsyncMock(return_value={"page-0"})
    with pytest.raises(RuntimeError, match="Cannot safely enumerate"):
        await search.refresh_document(client, "policy.pdf", url, write)
    write.assert_not_called()
    client.delete_documents.assert_not_called()


@pytest.mark.asyncio
async def test_search_refresh_enumerates_and_deletes_more_than_one_batch():
    url = search.published_blob_url("https://storage.example", "documents", "large.pdf")
    published = {"sourcefile": "large.pdf", "storageUrl": url}
    existing = MagicMock()
    existing.__aiter__.return_value = [{"id": f"page-{n}", **published} for n in range(1501)]
    existing.get_count = AsyncMock(return_value=1501)
    client = AsyncMock(search=AsyncMock(return_value=existing))
    client.get_document.return_value = published
    client.delete_documents.side_effect = lambda docs: [
        SimpleNamespace(key=doc["id"], succeeded=True) for doc in docs
    ]
    await search.refresh_document(client, "large.pdf", url, AsyncMock(return_value={"new-page"}))
    assert "top" not in client.search.call_args.kwargs
    assert [len(call.args[0]) for call in client.delete_documents.await_args_list] == [1000, 501]


@pytest.mark.parametrize(("group_exists", "actual", "exit_code"), [
    ("false", None, 0),
    ("true", None, 0),
    ("true", "", 0),
    ("true", {"subnet": None}, 1),
    ("true", {"subnet": ""}, 1),
    ("true", {"subnet": "/subscriptions/SANDBOX/resourceGroups/RG-TEST/providers/Microsoft.Network/virtualNetworks/VNET-TARGET/subnets/CONTAINER-APPS"}, 0),
    ("true", {"subnet": "/subscriptions/sandbox/resourceGroups/rg-test/providers/Microsoft.Network/virtualNetworks/unrelated/subnets/container-apps"}, 1),
    ("error", None, 2),
])
def test_upgrade_guard_checks_only_the_target_and_requires_its_subnet(tmp_path, monkeypatch, group_exists, actual, exit_code):
    az = tmp_path / "az"
    az.write_text(
        """#!/usr/bin/env sh
case "$*" in
  "group exists --name rg-test --subscription sandbox -o tsv")
    [ "$GROUP_EXISTS" != error ] || exit 2
    printf '%s\\n' "$GROUP_EXISTS"
    ;;
  "bicep build-params --file "*"private-storage-target.bicepparam --stdout")
    [ "$GROUP_EXISTS" = true ] || exit 3
    printf '%s\\n' "$PARAMETERS"
    ;;
  "containerapp env list --resource-group rg-test --subscription sandbox --query [?name == 'cae-target'].{subnet:properties.vnetConfiguration.infrastructureSubnetId} | [0] -o json")
    [ "$GROUP_EXISTS" = true ] || exit 3
    printf '%s' "$ACTUAL"
    ;;
  *) exit 3 ;;
esac
"""
    )
    az.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("AZURE_ENV_NAME", "test")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "sandbox")
    monkeypatch.setenv("GROUP_EXISTS", group_exists)
    subnet = "/subscriptions/sandbox/resourceGroups/rg-test/providers/Microsoft.Network/virtualNetworks/vnet-target/subnets/container-apps"
    monkeypatch.setenv("PARAMETERS", json.dumps({"parametersJson": json.dumps({
        "parameters": {"environment": {"value": "cae-target"}, "subnet": {"value": subnet}},
    })}))
    monkeypatch.setenv("ACTUAL", "" if actual == "" else json.dumps(actual))
    result = subprocess.run(["sh", str(RUNNER_PATH.with_name("check-private-storage-upgrade.sh"))],
                            capture_output=True, text=True)
    assert result.returncode == exit_code
    if exit_code == 1:
        assert "Select a new azd environment" in result.stderr
