#!/usr/bin/env python3

import runpy
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_BACKEND = REPO_ROOT / "upstream" / "app" / "backend"
sys.path.insert(0, str(UPSTREAM_BACKEND))

from prepdocslib.blobmanager import BlobManager
from prepdocslib.searchmanager import SearchManager, Section


update_content = SearchManager.update_content


async def skip_document_upload(self: BlobManager, file: Any) -> None:
    return None


async def skip_image_upload(self: BlobManager, *args: Any, **kwargs: Any) -> None:
    return None


async def replace_indexed_sections(self: SearchManager, sections: list[Section], url: str | None = None) -> None:
    if sections:
        # In-place upserts leave stale sections when a replacement document has fewer chunks.
        await self.remove_content(sections[0].content.filename())
        await update_content(self, sections, url=url)


BlobManager.upload_blob = skip_document_upload
BlobManager.upload_document_image = skip_image_upload
SearchManager.update_content = replace_indexed_sections

runpy.run_path(str(UPSTREAM_BACKEND / "prepdocs.py"), run_name="__main__")