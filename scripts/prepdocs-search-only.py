#!/usr/bin/env python3

import os
import runpy
import sys
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from azure.search.documents.aio import SearchClient
    from azure.search.documents.models import IndexingResult


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "citation-uploader"))

from citation_search import delete_batches, published_blob_url, section_filter, verify_results, verify_section_count


async def refresh_document(
    client: "SearchClient", filename: str, write_replacement: Callable[[], Awaitable[set[str]]],
) -> None:
    existing = await client.search(
        search_text="", filter=section_filter(filename), select=["id"], include_total_count=True,
    )
    previous_ids = {result["id"] async for result in existing}
    verify_section_count(filename, previous_ids, await existing.get_count())

    written_ids = await write_replacement()
    if not written_ids:
        raise RuntimeError(f"Search did not write any replacement sections for {filename}")
    for batch in delete_batches(previous_ids - written_ids):
        verify_results("delete", {doc["id"] for doc in batch}, await client.delete_documents(batch))


def main() -> None:
    upstream = ROOT / "upstream" / "app" / "backend"
    sys.path.insert(0, str(upstream))

    from azure.search.documents.aio import SearchClient
    from prepdocslib import strategy
    from prepdocslib.blobmanager import BlobManager
    from prepdocslib.searchmanager import SearchManager, Section

    update_content = SearchManager.update_content
    acknowledged = ContextVar[set[str]]("acknowledged_sections")

    class VerifiedSearchClient(SearchClient):
        async def upload_documents(self, documents: list[dict], **kwargs: Any) -> list["IndexingResult"]:
            results = await super().upload_documents(documents, **kwargs)
            keys = {document["id"] for document in documents}
            verify_results("upload", keys, results)
            acknowledged.get().update(keys)
            return results

    async def skip_document_upload(self: BlobManager, file: Any) -> None:
        return None

    async def skip_image_upload(self: BlobManager, *args: Any, **kwargs: Any) -> None:
        return None

    async def replace_indexed_sections(self: SearchManager, sections: list[Section], url: str | None = None) -> None:
        filename = sections[0].content.filename()
        url = published_blob_url(
            os.environ["AZURE_STORAGE_BLOB_ENDPOINT"], os.environ["AZURE_STORAGE_CONTAINER"], filename,
        )

        async def write_replacement() -> set[str]:
            keys: set[str] = set()
            token = acknowledged.set(keys)
            try:
                await update_content(self, sections, url=url)
                return keys
            finally:
                acknowledged.reset(token)

        async with self.search_info.create_search_client() as client:
            await refresh_document(client, filename, write_replacement)

    strategy.SearchClient = VerifiedSearchClient
    BlobManager.upload_blob = skip_document_upload
    BlobManager.upload_document_image = skip_image_upload
    SearchManager.update_content = replace_indexed_sections
    runpy.run_path(str(upstream / "prepdocs.py"), run_name="__main__")


if __name__ == "__main__":
    main()