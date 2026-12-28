#!/usr/bin/env python3

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
UPLOADER = ROOT / "app" / "citation-uploader"


def az_output(subscription: str, arguments: list[str]) -> str:
    result = subprocess.run(["az", *arguments, "--subscription", subscription], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"Azure CLI failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def main() -> None:
    subscription = os.environ["AZURE_SUBSCRIPTION_ID"]
    resource_group = os.environ["RESOURCE_GROUP_NAME"]
    registry = os.environ["AZURE_CONTAINER_REGISTRY_NAME"]
    registry_endpoint = os.environ["AZURE_CONTAINER_REGISTRY_ENDPOINT"]
    job = os.environ["CITATION_UPLOAD_JOB_NAME"]
    source = ROOT / "upstream" / "data"
    if not source.is_dir() or source.is_symlink():
        raise RuntimeError(f"Document source not found: {source}")
    links = [path for path in source.rglob("*") if path.is_symlink()]
    if links:
        raise ValueError(f"Document source contains a symbolic link: {links[0]}")

    image = f"citation-uploader:{uuid.uuid4().hex}"
    build_args = []
    if index_url := os.environ.get("PIP_INDEX_URL"):
        parsed = urlsplit(index_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("PIP_INDEX_URL must be an HTTPS URL without credentials, a query, or a fragment")
        build_args = ["--build-arg", f"PIP_INDEX_URL={index_url}"]

    with tempfile.TemporaryDirectory(prefix="citation-upload-") as directory:
        context = Path(directory)
        for name in ("Dockerfile", "requirements.txt", "upload.py"):
            shutil.copy2(UPLOADER / name, context / name)
        staged_documents = context / "documents"
        shutil.copytree(source, staged_documents, symlinks=True, ignore=shutil.ignore_patterns(".*", "*.md5"))
        print("Indexing the staged citation documents...", flush=True)
        subprocess.run(
            [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "scripts" / "prepdocs-search-only.py"),
             f"{staged_documents}/*", "--verbose"],
            check=True,
        )
        for checksum in staged_documents.rglob("*.md5"):
            checksum.unlink()

        subprocess.run(
            ["az", "acr", "build", "--subscription", subscription, "--registry", registry,
             "--image", image, *build_args, "--file", "Dockerfile", "."],
            cwd=context,
            check=True,
        )

        template = json.loads(az_output(subscription, [
            "containerapp", "job", "show", "--resource-group", resource_group,
            "--name", job, "--query", "properties.template", "-o", "json",
        ]))
        containers = [container for container in template["containers"] if container["name"] == "citations"]
        if len(containers) != 1:
            raise RuntimeError("Citation upload job must contain exactly one citations container")
        containers[0]["image"] = f"{registry_endpoint}/{image}"
        template_path = context / "execution.json"
        template_path.write_text(json.dumps(template), encoding="utf-8")
        execution = az_output(
            subscription,
            [
                "containerapp", "job", "start", "--resource-group", resource_group,
                "--name", job, "--yaml", str(template_path), "--query", "name", "-o", "tsv",
            ]
        )
    if not execution:
        raise RuntimeError("Citation upload job did not return an execution name")

    deadline = time.monotonic() + 2100
    while time.monotonic() < deadline:
        status = az_output(
            subscription,
            [
                "containerapp", "job", "execution", "show", "--resource-group", resource_group,
                "--name", job, "--job-execution-name", execution, "--query", "properties.status", "-o", "tsv",
            ]
        )
        if status == "Succeeded":
            print(f"Citation upload succeeded: {execution}", flush=True)
            return
        if status in {"Failed", "Stopped"}:
            raise RuntimeError(f"Citation upload {status.lower()}: {execution}")
        if status not in {"Unknown", "Running", "Processing", "Degraded"}:
            raise RuntimeError(f"Citation upload returned unexpected status {status!r}: {execution}")
        time.sleep(10)
    raise TimeoutError(f"Citation upload did not finish in time: {execution}")


if __name__ == "__main__":
    main()
