import importlib.util
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest


MODULE_PATH = Path(__file__).resolve().parents[2] / "app" / "citation-uploader" / "upload.py"
spec = importlib.util.spec_from_file_location("citation_upload", MODULE_PATH)
upload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upload)

RUNNER_PATH = Path(__file__).resolve().parents[1] / "run-citation-upload.py"
runner_spec = importlib.util.spec_from_file_location("citation_upload_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(runner_spec)
runner_spec.loader.exec_module(runner)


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


def test_upload_uses_managed_identity_and_document_container(tmp_path, monkeypatch):
    (tmp_path / "policy.pdf").write_bytes(b"%PDF")
    monkeypatch.setenv("AZURE_CLIENT_ID", "identity-client-id")
    monkeypatch.setenv("AZURE_STORAGE_BLOB_ENDPOINT", "https://example.blob.core.windows.net")
    monkeypatch.setenv("AZURE_STORAGE_CONTAINER", "documents")
    credential = MagicMock()
    service = MagicMock()
    monkeypatch.setattr(upload, "ManagedIdentityCredential", credential)
    monkeypatch.setattr(upload, "BlobServiceClient", service)
    container = service.return_value.__enter__.return_value.get_container_client.return_value
    content = []
    container.upload_blob.side_effect = lambda **kwargs: content.append(kwargs["data"].read())

    upload.main(tmp_path)

    credential.assert_called_once_with(client_id="identity-client-id")
    kwargs = container.upload_blob.call_args.kwargs
    assert kwargs["name"] == "policy.pdf"
    assert content == [b"%PDF"]
    assert kwargs["overwrite"] is True
    assert kwargs["content_settings"].content_type == "application/pdf"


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
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    return source


def test_failed_ingestion_stops_before_remote_build(citation_source, monkeypatch):
    def fail(command, **kwargs):
        assert command[0].endswith("/.venv/bin/python")
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(runner.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        runner.main()


def test_failed_job_execution_is_reported(citation_source, monkeypatch):
    (citation_source / "policy.pdf.md5").write_text("source checksum")
    (citation_source / ".local-notes").write_text("not for publication")
    statuses = iter(["Unknown", "Failed"])
    staged = None

    def run(command, **kwargs):
        nonlocal staged
        if command[0].endswith("/.venv/bin/python"):
            staged = Path(command[-2]).parent
            assert [path.name for path in staged.iterdir()] == ["policy.pdf"]
            (staged / "policy.pdf.md5").write_text("prepdocs checksum")
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command[0] == "az"
        assert command[command.index("--subscription") + 1] == "deployment-subscription"
        if "build" in command:
            assert staged == kwargs["cwd"] / "documents"
            assert [path.name for path in staged.iterdir()] == ["policy.pdf"]
            assert (staged / "policy.pdf").read_bytes() == b"%PDF"
        if "start" in command:
            template = json.loads(Path(command[command.index("--yaml") + 1]).read_text())
            assert template["containers"][0]["env"] == [{"name": "AZURE_CLIENT_ID", "value": "identity"}]
            assert template["containers"][0]["image"].startswith("registry.example/citation-uploader:")
            return subprocess.CompletedProcess(command, 0, "execution-1\n", "")
        if "show" in command and "execution" not in command:
            template = {"containers": [{"name": "citations", "image": "placeholder", "env": [
                {"name": "AZURE_CLIENT_ID", "value": "identity"}
            ]}]}
            return subprocess.CompletedProcess(command, 0, json.dumps(template), "")
        if "show" in command:
            return subprocess.CompletedProcess(command, 0, f"{next(statuses)}\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="failed: execution-1"):
        runner.main()
