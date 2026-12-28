import mimetypes
import os
import sys
from pathlib import Path

from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobServiceClient, ContentSettings


def document_files(root: Path) -> list[Path]:
    if not root.is_dir():
        raise ValueError(f"Document directory does not exist: {root}")
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file()
        and not path.name.endswith(".md5")
        and not any(part.startswith(".") for part in path.relative_to(root).parts)
    )
    if not files:
        raise ValueError(f"No documents found in {root}")
    names: set[str] = set()
    for path in files:
        if path.is_symlink():
            raise ValueError(f"Document is a symbolic link: {path}")
        if path.name in names:
            raise ValueError(f"Duplicate document name: {path.name}")
        names.add(path.name)
    return files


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
