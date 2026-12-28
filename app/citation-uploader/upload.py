import argparse
import mimetypes
import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from azure.search.documents import SearchClient
from azure.storage.blob import BlobServiceClient, ContainerClient, ContentSettings
from citation_documents import document_files
from citation_search import delete_batches, published_blob_url, verify_results, verify_section_count


PUBLISHER_KEY = "sandbox_citation_publisher"
ADOPTION_KEY = "sandbox_citation_adopt"
PUBLISHER_VERSION = "v1"


def check_destinations(container: ContainerClient, files: list[Path]) -> dict[str, str]:
    existing = {}
    collisions = []
    for path in files:
        try:
            blob = container.get_blob_client(path.name).get_blob_properties()
        except ResourceNotFoundError as error:
            if getattr(error, "error_code", None) != "BlobNotFound":
                raise
            continue
        metadata = blob.metadata or {}
        if PUBLISHER_VERSION not in (metadata.get(PUBLISHER_KEY), metadata.get(ADOPTION_KEY)):
            collisions.append(path.name)
        elif not blob.etag:
            raise RuntimeError(f"Cannot safely overwrite {path.name}: missing Blob ETag")
        else:
            existing[path.name] = blob.etag
    if collisions:
        raise RuntimeError(
            f"Untracked Blob name collision: {', '.join(collisions)}. "
            f"Preserve or move these files, or explicitly adopt verified legacy blobs with {ADOPTION_KEY}=v1."
        )
    return existing


def retire_documents(container: ContainerClient, search: SearchClient, endpoint: str, current_names: set[str]) -> None:
    retired = [
        blob for blob in container.list_blobs(include=["metadata"])
        if blob.name not in current_names and (blob.metadata or {}).get(PUBLISHER_KEY) == PUBLISHER_VERSION
    ]
    for blob in retired:
        if not blob.etag:
            raise RuntimeError(f"Cannot safely retire {blob.name}: missing Blob ETag")

    retired_names = {blob.name for blob in retired}
    blob_host = urlsplit(endpoint).hostname
    container_prefix = f"/{container.container_name}/"
    sections = search.search(
        search_text="", select=["id", "sourcefile", "sourcepage", "storageUrl"], include_total_count=True,
    )
    seen: set[str] = set()
    stale: set[str] = set()
    conflicts: set[str] = set()
    for section in sections:
        key = section["id"]
        seen.add(key)
        filename = section.get("sourcefile")
        storage_url = section.get("storageUrl") or ""
        if filename and filename not in current_names and storage_url == published_blob_url(
            endpoint, container.container_name, filename,
        ):
            stale.add(key)
            continue

        if retired_names:
            # The RAG app resolves its own citations by source page, not by storageUrl.
            sourcepage = (section.get("sourcepage") or "").split("#", 1)[0]
            url = urlsplit(storage_url)
            path = unquote(url.path)
            if url.hostname == blob_host and path.startswith(container_prefix):
                blob_name = path.removeprefix(container_prefix)
                if blob_name in retired_names:
                    conflicts.add(f"{key}: {blob_name}")
            if sourcepage in retired_names:
                conflicts.add(f"{key}: {sourcepage}")
    verify_section_count("the citation index", seen, sections.get_count())
    if conflicts:
        raise RuntimeError(f"Retained Search sections reference blobs selected for retirement: {', '.join(sorted(conflicts))}")
    for batch in delete_batches(stale):
        verify_results("delete", {doc["id"] for doc in batch}, search.delete_documents(batch))

    for blob in retired:
        container.delete_blob(blob.name, etag=blob.etag, match_condition=MatchConditions.IfNotModified)
        print(f"Retired {blob.name}", flush=True)


def main(root: Path, *, check_only: bool = False) -> None:
    files = document_files(root)
    endpoint = os.environ["AZURE_STORAGE_BLOB_ENDPOINT"]
    container_name = os.environ["AZURE_STORAGE_CONTAINER"]
    with ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"]) as credential:
        with BlobServiceClient(endpoint, credential=credential) as service:
            container = service.get_container_client(container_name)
            existing = check_destinations(container, files)
            if check_only:
                print("Citation destination check passed", flush=True)
                return
            for path in files:
                etag = existing.get(path.name)
                conditions = {"etag": etag, "match_condition": MatchConditions.IfNotModified} if etag else {}
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                with path.open("rb") as document:
                    container.upload_blob(
                        name=path.name,
                        data=document,
                        overwrite=etag is not None,
                        content_settings=ContentSettings(content_type=content_type),
                        metadata={PUBLISHER_KEY: PUBLISHER_VERSION},
                        **conditions,
                    )
                print(f"Uploaded {path.name}", flush=True)
            with SearchClient(
                endpoint=os.environ["AZURE_SEARCH_ENDPOINT"], index_name=os.environ["AZURE_SEARCH_INDEX"],
                credential=credential,
            ) as search:
                retire_documents(container, search, endpoint, {path.name for path in files})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    main(args.root, check_only=args.check)
