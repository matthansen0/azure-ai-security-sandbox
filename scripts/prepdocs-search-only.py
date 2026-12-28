#!/usr/bin/env python3

import argparse
import asyncio
import os
import runpy
import sys
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from glob import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

from azure.core.exceptions import ResourceNotFoundError

if TYPE_CHECKING:
    from azure.search.documents.aio import SearchClient
    from azure.search.documents.models import IndexingResult


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "citation-uploader"))

from citation_documents import document_files
from citation_search import (
    adoption_url,
    delete_batches,
    published_blob_url,
    section_filter,
    verify_results,
    verify_section_count,
)


def verify_section_owner(section: dict, key: str, filename: str, url: str) -> None:
    if section.get("sourcefile") != filename or section.get("storageUrl") not in (url, adoption_url(url)):
        raise RuntimeError(
            f"Untracked Search section {key} conflicts with {filename}. "
            f"Preserve or move the section, or explicitly adopt it if verified as a legacy sample: {adoption_url(url)}"
        )


async def existing_owned_keys(client: "SearchClient", keys: set[str], filename: str, url: str) -> set[str]:
    async def check(key: str) -> str | None:
        try:
            section = await client.get_document(key, selected_fields=["sourcefile", "storageUrl"])
        except ResourceNotFoundError:
            return None
        verify_section_owner(section, key, filename, url)
        return key

    found = set()
    ordered = sorted(keys)
    for offset in range(0, len(ordered), 16):
        batch = await asyncio.gather(*(check(key) for key in ordered[offset:offset + 16]))
        found.update(key for key in batch if key is not None)
    return found


async def refresh_document(
    client: "SearchClient", filename: str, url: str, write_replacement: Callable[[], Awaitable[set[str]]],
) -> None:
    existing = await client.search(
        search_text="", filter=section_filter(filename),
        select=["id", "sourcefile", "storageUrl"], include_total_count=True,
    )
    previous_ids = set()
    async for section in existing:
        key = section["id"]
        verify_section_owner(section, key, filename, url)
        previous_ids.add(key)
    verify_section_count(filename, previous_ids, await existing.get_count())

    written_ids = await write_replacement()
    if not written_ids:
        raise RuntimeError(f"Search did not write any replacement sections for {filename}")
    stale = await existing_owned_keys(client, previous_ids - written_ids, filename, url)
    for batch in delete_batches(stale):
        verify_results("delete", {doc["id"] for doc in batch}, await client.delete_documents(batch))


def main(root: Path, *, verbose: bool = False) -> None:
    expected = {path.name for path in document_files(root)}
    refreshed: set[str] = set()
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
            keys = {document["id"] for document in documents}
            await existing_owned_keys(self, keys, documents[0]["sourcefile"], documents[0]["storageUrl"])
            results = await super().upload_documents(documents, **kwargs)
            verify_results("upload", keys, results)
            acknowledged.get().update(keys)
            return results

    async def skip_document_upload(self: BlobManager, file: Any) -> None:
        return None

    async def skip_image_upload(self: BlobManager, *args: Any, **kwargs: Any) -> None:
        return None

    async def replace_indexed_sections(self: SearchManager, sections: list[Section], url: str | None = None) -> None:
        filename = sections[0].content.filename()
        if filename not in expected:
            raise RuntimeError(f"Search returned an unexpected staged file: {filename}")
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
            await refresh_document(client, filename, url, write_replacement)
        refreshed.add(filename)

    strategy.SearchClient = VerifiedSearchClient
    BlobManager.upload_blob = skip_document_upload
    BlobManager.upload_document_image = skip_image_upload
    SearchManager.update_content = replace_indexed_sections
    original_args = sys.argv[1:]
    try:
        sys.argv[1:] = [escape(str(root)), *(["--verbose"] if verbose else [])]
        runpy.run_path(str(upstream / "prepdocs.py"), run_name="__main__")
    finally:
        sys.argv[1:] = original_args
    if missing := expected - refreshed:
        raise RuntimeError(f"Search did not confirm sections for staged files: {', '.join(sorted(missing))}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--verbose", action="store_true")
    options = parser.parse_args()
    main(options.root, verbose=options.verbose)