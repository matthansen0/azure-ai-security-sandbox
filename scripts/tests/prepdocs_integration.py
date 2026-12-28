import asyncio
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "upstream" / "app" / "backend"))

from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import ResourceNotFoundError
from azure.search.documents.aio import SearchClient
from prepdocslib import strategy
from prepdocslib.blobmanager import BlobManager
from prepdocslib.strategy import SearchInfo

with patch("tiktoken.encoding_for_model"):
    from prepdocslib.searchmanager import SearchManager, Section


class PrepdocsWiringTest(unittest.TestCase):
    def test_upstream_writer_is_verified_and_blob_upload_is_suppressed(self):
        self.exercise_writer()

    def test_upstream_writer_rejects_replacement_key_owned_by_another_source(self):
        self.exercise_writer(collision=True)

    def test_corpus_fails_when_any_staged_file_has_no_acknowledged_sections(self):
        self.exercise_writer(missing=True)

    def exercise_writer(self, *, collision=False, missing=False):
        spec = importlib.util.spec_from_file_location("citation_search_integration", ROOT / "scripts" / "prepdocs-search-only.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        existing = MagicMock()
        existing.__aiter__.return_value = []
        existing.get_count = AsyncMock(return_value=0)
        uploads = []

        async def upload(client, documents, **kwargs):
            uploads.extend(documents)
            return [SimpleNamespace(key=doc["id"], succeeded=True) for doc in documents]

        async def exercise():
            info = SearchInfo("https://example.search.windows.net", AzureKeyCredential("test"), "sample-citations")
            manager = SearchManager(info)
            content = SimpleNamespace(filename=lambda: "policy.pdf", filename_to_id=lambda: "policy", acls={})
            chunk = SimpleNamespace(text="sample", page_num=0)
            await manager.update_content([Section(chunk, content)])
            blob = BlobManager.__new__(BlobManager)
            self.assertIsNone(await blob.upload_blob(content))
            self.assertIsNone(await blob.upload_document_image(content))

        lookup = AsyncMock(
            return_value={"sourcefile": "another.pdf", "storageUrl": "https://manual.example/another.pdf"},
            side_effect=None if collision else ResourceNotFoundError("document not found"),
        )
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(strategy, "SearchClient", SearchClient), \
                patch.object(SearchManager, "update_content", SearchManager.update_content), \
                patch.object(BlobManager, "upload_blob", BlobManager.upload_blob), \
                patch.object(BlobManager, "upload_document_image", BlobManager.upload_document_image), \
                patch.object(SearchClient, "search", AsyncMock(return_value=existing)), \
                patch.object(SearchClient, "get_document", lookup), \
                patch.object(SearchClient, "upload_documents", upload), \
                patch.dict("os.environ", {
                    "AZURE_STORAGE_BLOB_ENDPOINT": "https://example.blob.core.windows.net",
                    "AZURE_STORAGE_CONTAINER": "sample-citations",
                }), \
                patch.object(module.runpy, "run_path", side_effect=lambda *args, **kwargs: asyncio.run(exercise())):
            root = Path(directory)
            (root / "policy.pdf").touch()
            if missing:
                (root / "blank.pdf").touch()
                with self.assertRaisesRegex(RuntimeError, "Search did not confirm sections for staged files: blank.pdf"):
                    module.main(root)
            elif collision:
                with self.assertRaisesRegex(RuntimeError, "Untracked Search section policy-page-0"):
                    module.main(root)
                self.assertEqual(uploads, [])
            else:
                module.main(root)

        lookup.assert_awaited_once_with("policy-page-0", selected_fields=["sourcefile", "storageUrl"])
        if collision:
            return
        self.assertEqual([document["id"] for document in uploads], ["policy-page-0"])
        self.assertEqual(uploads[0]["sourcefile"], "policy.pdf")
        self.assertEqual(
            uploads[0]["storageUrl"], "https://example.blob.core.windows.net/sample-citations/policy.pdf#sandbox-citations-v1",
        )


if __name__ == "__main__":
    unittest.main()
