from collections.abc import Iterator
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from azure.search.documents.models import IndexingResult


PUBLISHED_FRAGMENT = "#sandbox-citations-v1"
ADOPTION_FRAGMENT = "#sandbox-citations-adopt-v1"


def published_blob_url(endpoint: str, container: str, filename: str) -> str:
    # The fragment distinguishes sandbox publications from other writers of the same URL.
    return f"{endpoint.rstrip('/')}/{container}/{quote(filename, safe='')}{PUBLISHED_FRAGMENT}"


def adoption_url(published_url: str) -> str:
    return published_url.removesuffix(PUBLISHED_FRAGMENT) + ADOPTION_FRAGMENT


def section_filter(filename: str, published_url: str | None = None) -> str:
    def literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    by_filename = f"sourcefile eq {literal(filename)}"
    if published_url is None:
        return by_filename
    return f"{by_filename} and storageUrl eq {literal(published_url)}"


def verify_section_count(filename: str, ids: set[str], expected: int | None) -> None:
    if expected != len(ids):
        raise RuntimeError(f"Cannot safely enumerate all existing Search sections for {filename}")


def delete_batches(ids: set[str]) -> Iterator[list[dict[str, str]]]:
    keys = sorted(ids)
    for offset in range(0, len(keys), 1000):
        yield [{"id": key} for key in keys[offset:offset + 1000]]


def verify_results(action: str, expected: set[str], results: list["IndexingResult"]) -> None:
    errors = [f"{result.key}: {result.error_message}" for result in results if not result.succeeded]
    if errors:
        raise RuntimeError(f"Search {action} failed: {'; '.join(errors)}")
    if {result.key for result in results} != expected:
        raise RuntimeError(f"Search {action} did not acknowledge every document")
