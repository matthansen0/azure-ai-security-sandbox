import mimetypes
import os
import sys
from pathlib import Path

from azure.core import MatchConditions
from azure.identity import ManagedIdentityCredential
from azure.search.documents import SearchClient
from azure.storage.blob import BlobServiceClient, ContainerClient, ContentSettings
from citation_documents import document_files
from citation_search import delete_batches, published_blob_url, section_filter, verify_results, verify_section_count


PUBLISHER_KEY = "sandbox_citation_publisher"
PUBLISHER_VERSION = "v1"


def retire_documents(container: ContainerClient, search: SearchClient, endpoint: str, current_names: set[str]) -> None:
    retired = [
        blob for blob in container.list_blobs(include=["metadata"])
        if blob.name not in current_names and (blob.metadata or {}).get(PUBLISHER_KEY) == PUBLISHER_VERSION
    ]
    for blob in retired:
        if not blob.etag:
            raise RuntimeError(f"Cannot safely retire {blob.name}: missing Blob ETag")
        url = published_blob_url(endpoint, container.container_name, blob.name)
        sections = search.search(
            search_text="", filter=section_filter(blob.name, url), select=["id"], include_total_count=True,
        )
        ids = {section["id"] for section in sections}
        verify_section_count(blob.name, ids, sections.get_count())
        for batch in delete_batches(ids):
            verify_results("delete", {doc["id"] for doc in batch}, search.delete_documents(batch))
        container.delete_blob(blob.name, etag=blob.etag, match_condition=MatchConditions.IfNotModified)
        print(f"Retired {blob.name}", flush=True)


def main(root: Path) -> None:
    files = document_files(root)
    endpoint = os.environ["AZURE_STORAGE_BLOB_ENDPOINT"]
    container_name = os.environ["AZURE_STORAGE_CONTAINER"]
    with ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"]) as credential:
        with BlobServiceClient(endpoint, credential=credential) as service:
            container = service.get_container_client(container_name)
            for path in files:
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                with path.open("rb") as document:
                    container.upload_blob(
                        name=path.name,
                        data=document,
                        overwrite=True,
                        content_settings=ContentSettings(content_type=content_type),
                        metadata={PUBLISHER_KEY: PUBLISHER_VERSION},
                    )
                print(f"Uploaded {path.name}", flush=True)
            with SearchClient(
                endpoint=os.environ["AZURE_SEARCH_ENDPOINT"], index_name=os.environ["AZURE_SEARCH_INDEX"],
                credential=credential,
            ) as search:
                retire_documents(container, search, endpoint, {path.name for path in files})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
