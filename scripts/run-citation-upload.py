#!/usr/bin/env python3

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
UPLOADER = ROOT / "app" / "citation-uploader"
sys.path.insert(0, str(UPLOADER))

from citation_documents import document_files


class AzureCliError(RuntimeError):
    pass


def az_output(subscription: str, arguments: list[str], *, timeout: float | None = None) -> str:
    result = subprocess.run(
        ["az", *arguments, "--subscription", subscription], capture_output=True, text=True, timeout=timeout,
    )
    if result.returncode:
        raise AzureCliError(f"Azure CLI failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


class PublicationLease:
    def __init__(self, subscription: str, resource_group: str, storage: str, container: str):
        self.subscription = subscription
        self.uri = (
            f"https://management.azure.com/subscriptions/{subscription}/resourceGroups/{resource_group}"
            f"/providers/Microsoft.Storage/storageAccounts/{storage}/blobServices/default"
            f"/containers/{container}/lease?api-version=2023-05-01"
        )
        self.lease_id = str(uuid.uuid4())
        self.safe_to_release = True

    def request(self, body: dict) -> str:
        return az_output(self.subscription, [
            "rest", "--method", "post", "--uri", self.uri, "--body", json.dumps(body), "-o", "json",
        ])

    def __enter__(self):
        print("Acquiring the citation publication lease; see troubleshooting if acquisition is interrupted.", flush=True)
        response = json.loads(self.request({
            "action": "Acquire", "leaseDuration": -1, "proposedLeaseId": self.lease_id,
        }))
        if response.get("leaseId") != self.lease_id:
            raise RuntimeError("Citation publication lease response did not confirm the requested lease")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.safe_to_release:
            self.request({"action": "Release", "leaseId": self.lease_id})
        else:
            print("Citation publication lease retained: confirm all executions are terminal before recovery.",
                  file=sys.stderr, flush=True)


def main() -> None:
    subscription = os.environ["AZURE_SUBSCRIPTION_ID"]
    resource_group = os.environ["RESOURCE_GROUP_NAME"]
    registry = os.environ["AZURE_CONTAINER_REGISTRY_NAME"]
    registry_endpoint = os.environ["AZURE_CONTAINER_REGISTRY_ENDPOINT"]
    job = os.environ["CITATION_UPLOAD_JOB_NAME"]
    storage = os.environ["AZURE_STORAGE_ACCOUNT"]
    container = os.environ["AZURE_STORAGE_CONTAINER"]
    source = ROOT / "upstream" / "data"
    files = document_files(source)

    upload_id = uuid.uuid4().hex
    image = f"citation-uploader:{upload_id}"
    build_args = ["--build-arg", f"CITATION_UPLOAD_ID={upload_id}"]
    if index_url := os.environ.get("PIP_INDEX_URL"):
        parsed = urlsplit(index_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("PIP_INDEX_URL must be an HTTPS URL without credentials, a query, or a fragment")
        build_args.extend(["--build-arg", f"PIP_INDEX_URL={index_url}"])

    with PublicationLease(subscription, resource_group, storage, container) as lease:
        publish(subscription, resource_group, registry, registry_endpoint, job, source, files, image, build_args, lease)


def publish(subscription: str, resource_group: str, registry: str, registry_endpoint: str, job: str,
            source: Path, files: list[Path], image: str, build_args: list[str], lease: PublicationLease) -> None:
    with tempfile.TemporaryDirectory(prefix="citation-upload-") as directory:
        context = Path(directory)
        for name in ("Dockerfile", "requirements.txt", "upload.py", "citation_documents.py", "citation_search.py"):
            shutil.copy2(UPLOADER / name, context / name)
        staged_documents = context / "documents"
        for file in files:
            staged = staged_documents / file.relative_to(source)
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, staged, follow_symlinks=False)
        document_files(staged_documents)
        subprocess.run(
            ["az", "acr", "build", "--subscription", subscription, "--registry", registry,
             "--image", image, *build_args, "--file", "Dockerfile", "."],
            cwd=context,
            check=True,
        )

        print(f"Built {registry_endpoint}/{image}; preserve it until the job is terminal.", flush=True)
        try:
            job_settings = json.loads(az_output(subscription, [
                "containerapp", "job", "show", "--resource-group", resource_group,
                "--name", job, "--query",
                "properties.{template:template, timeout:configuration.replicaTimeout, retries:configuration.replicaRetryLimit}",
                "-o", "json",
            ]))
            timeout = job_settings["timeout"]
            retries = job_settings["retries"]
            if not isinstance(timeout, int) or timeout <= 0 or not isinstance(retries, int) or retries < 0:
                raise RuntimeError("Citation job returned invalid replica timeout or retry settings")
            # Budget for container startup, retry backoff, and terminal status reporting.
            execution_timeout = (timeout + 300) * (1 + retries)
            template = job_settings["template"]
            containers = [container for container in template["containers"] if container["name"] == "citations"]
            if len(containers) != 1:
                raise RuntimeError("Citation upload job must contain exactly one citations container")
            container = containers[0]
            env = {item["name"]: item.get("value") for item in container.get("env", [])}
            for name in ("AZURE_STORAGE_BLOB_ENDPOINT", "AZURE_STORAGE_CONTAINER", "AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_INDEX"):
                if env.get(name) != os.environ[name]:
                    raise RuntimeError(f"Citation job {name} does not match the deployment output; reprovision first")
            container["image"] = f"{registry_endpoint}/{image}"
            container["command"] = ["python", "/app/upload.py"]
            template_path = context / "execution.json"

            container["args"] = ["/documents", "--check"]
            template_path.write_text(json.dumps(template), encoding="utf-8")
            run_job(subscription, resource_group, job, template_path, lease, "destination check", execution_timeout)

            print("Indexing the staged citation documents...", flush=True)
            subprocess.run(
                [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "prepdocs-search-only.py"),
                 str(staged_documents), "--verbose"],
                check=True,
            )

            container["args"] = ["/documents"]
            template_path.write_text(json.dumps(template), encoding="utf-8")
            run_job(subscription, resource_group, job, template_path, lease, "upload", execution_timeout)
        finally:
            if lease.safe_to_release:
                az_output(subscription, [
                    "acr", "repository", "delete", "--name", registry, "--image", image, "--yes", "-o", "none",
                ])


def run_job(subscription: str, resource_group: str, job: str, template_path: Path,
            lease: PublicationLease, phase: str, execution_timeout: int) -> None:
    lease.safe_to_release = False
    execution = az_output(subscription, [
        "containerapp", "job", "start", "--resource-group", resource_group,
        "--name", job, "--yaml", str(template_path), "--query", "name", "-o", "tsv",
    ])
    if not execution:
        raise RuntimeError(f"Citation {phase} job did not return an execution name")
    print(f"Citation {phase} started: {execution}", flush=True)

    deadline = time.monotonic() + execution_timeout
    read_failures = 0
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            status = az_output(subscription, [
                "containerapp", "job", "execution", "show", "--resource-group", resource_group,
                "--name", job, "--job-execution-name", execution, "--query", "properties.status", "-o", "tsv",
            ], timeout=min(60, remaining))
        except (AzureCliError, subprocess.TimeoutExpired) as exc:
            read_failures += 1
            if read_failures == 3:
                raise RuntimeError(f"Could not read citation {phase} status after 3 attempts: {execution}") from exc
            print(f"Citation {phase} status read failed ({read_failures}/3) for {execution}: {exc}",
                  file=sys.stderr, flush=True)
        else:
            read_failures = 0
            if status in {"Succeeded", "Failed", "Stopped"}:
                lease.safe_to_release = True
                if status != "Succeeded":
                    raise RuntimeError(f"Citation {phase} {status.lower()}: {execution}; check the job execution logs")
                print(f"Citation {phase} succeeded: {execution}", flush=True)
                return
            if status not in {"Unknown", "Running", "Processing", "Degraded"}:
                raise RuntimeError(f"Citation {phase} returned unexpected status {status!r}: {execution}")
        time.sleep(min(10, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"Citation {phase} did not finish in time: {execution}")


if __name__ == "__main__":
    main()
