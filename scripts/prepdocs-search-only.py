#!/usr/bin/env python3

import runpy
import sys
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from azure.search.documents.aio import SearchClient
    from azure.search.documents.models import IndexingResult


def verify_results(action: str, expected: set[str], results: list["IndexingResult"]) -> None:
    errors = [f"{result.key}: {result.error_message}" for result in results if not result.succeeded]
    if errors:
        raise RuntimeError(f"Search {action} failed: {'; '.join(errors)}")
    if {result.key for result in results} != expected:
        raise RuntimeError(f"Search {action} did not acknowledge every document")


async def refresh_document(
    client: "SearchClient", filename: str, write_replacement: Callable[[], Awaitable[set[str]]],
) -> None:
    escaped = filename.replace("'", "''")
    existing = await client.search(
        search_text="", filter=f"sourcefile eq '{escaped}'", select=["id"], include_total_count=True,
    )
    previous_ids = {result["id"] async for result in existing}
    if await existing.get_count() != len(previous_ids):
        raise RuntimeError(f"Cannot safely enumerate all existing Search sections for {filename}")

    written_ids = await write_replacement()
    if not written_ids:
        raise RuntimeError(f"Search did not write any replacement sections for {filename}")
    stale_ids = previous_ids - written_ids
    stale = sorted(stale_ids)
    for offset in range(0, len(stale), 1000):
        batch = stale[offset:offset + 1000]
        result = await client.delete_documents([{"id": key} for key in batch])
        verify_results("delete", set(batch), result)


def main() -> None:
    upstream = Path(__file__).resolve().parents[1] / "upstream" / "app" / "backend"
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
        async def write_replacement() -> set[str]:
            keys: set[str] = set()
            token = acknowledged.set(keys)
            try:
                await update_content(self, sections, url=url)
                return keys
            finally:
                acknowledged.reset(token)

        async with self.search_info.create_search_client() as client:
            await refresh_document(client, sections[0].content.filename(), write_replacement)

    strategy.SearchClient = VerifiedSearchClient
    BlobManager.upload_blob = skip_document_upload
    BlobManager.upload_document_image = skip_image_upload
    SearchManager.update_content = replace_indexed_sections
    runpy.run_path(str(upstream / "prepdocs.py"), run_name="__main__")


if __name__ == "__main__":
    main()