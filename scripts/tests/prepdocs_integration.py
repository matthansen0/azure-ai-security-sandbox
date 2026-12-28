import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "upstream" / "app" / "backend"))

from azure.core.credentials import AzureKeyCredential
from azure.search.documents.aio import SearchClient
from prepdocslib.blobmanager import BlobManager
from prepdocslib.strategy import SearchInfo

with patch("tiktoken.encoding_for_model"):
    from prepdocslib.searchmanager import SearchManager, Section


class PrepdocsWiringTest(unittest.TestCase):
    def test_upstream_writer_is_verified_and_blob_upload_is_suppressed(self):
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
            info = SearchInfo("https://example.search.windows.net", AzureKeyCredential("test"), "documents")
            manager = SearchManager(info)
            content = SimpleNamespace(filename=lambda: "policy.pdf", filename_to_id=lambda: "policy", acls={})
            chunk = SimpleNamespace(text="sample", page_num=0)
            await manager.update_content([Section(chunk, content)])
            blob = BlobManager.__new__(BlobManager)
            self.assertIsNone(await blob.upload_blob(content))
            self.assertIsNone(await blob.upload_document_image(content))

        with patch.object(SearchClient, "search", AsyncMock(return_value=existing)), \
                patch.object(SearchClient, "upload_documents", upload), \
                patch.dict("os.environ", {
                    "AZURE_STORAGE_BLOB_ENDPOINT": "https://example.blob.core.windows.net",
                    "AZURE_STORAGE_CONTAINER": "documents",
                }), \
                patch.object(module.runpy, "run_path", side_effect=lambda *args, **kwargs: asyncio.run(exercise())):
            module.main()

        self.assertEqual([document["id"] for document in uploads], ["policy-page-0"])
        self.assertEqual(uploads[0]["sourcefile"], "policy.pdf")
        self.assertEqual(
            uploads[0]["storageUrl"], "https://example.blob.core.windows.net/documents/policy.pdf#sandbox-citations-v1",
        )


if __name__ == "__main__":
    unittest.main()
