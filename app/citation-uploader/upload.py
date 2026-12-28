import mimetypes
import os
import sys
from pathlib import Path

from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient, ContentSettings
from citation_documents import document_files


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
                    )
                print(f"Uploaded {path.name}", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
