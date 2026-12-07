"""
Behavioral spec for cs_tools.api.workflows.search.

Drives the real search() through a production RESTAPIClient wired to an in-memory httpx.MockTransport. No network
access occurs.

Search Data answers each page as its own query, and without a `sort by` the server does not keep the rows in the
same order between requests. Paging with record_offset then repeats some rows and never returns others, while the
row count still adds up. The fake server below does the same.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import json
import logging
import random

from cs_tools.api.client import RESTAPIClient
import httpx
import pytest

ANY_CLUSTER = "https://customer.thoughtspot.cloud"
# cs_tools.api.workflows RE-EXPORTS THE search FUNCTION UNDER THE MODULE'S NAME.
search_workflow = importlib.import_module("cs_tools.api.workflows.search")
WORKSHEET_GUID = "00000000-0000-0000-0000-000000000000"


class UnstableOrderServer:
    """Answers Search Data like ThoughtSpot: rows in a new order on every request, unless the query sorts them."""

    def __init__(self, n_rows: int):
        self.rows = [[f"incident-{i:06d}"] for i in range(n_rows)]
        self.searches = 0
        self._shuffler = random.Random(42)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)

        if request.url.path.endswith("metadata/search"):
            column = {"header": {"name": "Incident Id"}, "dataType": "VARCHAR"}
            return httpx.Response(
                200,
                json=[{"metadata_header": {"id": WORKSHEET_GUID}, "metadata_detail": {"columns": [column]}}],
            )

        self.searches += 1
        rows = sorted(self.rows) if "sort by" in payload["query_string"] else self._shuffled()
        offset, size = payload["record_offset"], payload["record_size"]
        page = rows[offset : offset + size]
        contents = {
            "available_data_row_count": len(page),
            "column_names": ["Incident Id"],
            "data_rows": page,
            "record_offset": offset,
            "record_size": size,
            "returned_data_row_count": len(page),
            "sampling_ratio": 1,
        }
        return httpx.Response(200, json={"contents": [contents]})

    def _shuffled(self) -> list[list[str]]:
        rows = list(self.rows)
        self._shuffler.shuffle(rows)
        return rows


def run_search(server: UnstableOrderServer, query: str, batch_size: int) -> list[dict]:
    client = RESTAPIClient(base_url=ANY_CLUSTER, wrapped_transport=httpx.MockTransport(server))
    coro = search_workflow.search(
        "TS: BI Server", query=query, timezone=dt.timezone.utc, batch_size=batch_size, http=client
    )
    return asyncio.run(coro)


def test_a_sorted_search_returns_every_row_once_across_pages():
    server = UnstableOrderServer(n_rows=250)

    rows = run_search(server, query="[incident id] sort by [incident id]", batch_size=100)

    assert server.searches == 3
    assert len(rows) == 250
    assert len({r["Incident Id"] for r in rows}) == 250


def test_paging_without_a_sort_is_reported(caplog: pytest.LogCaptureFixture):
    server = UnstableOrderServer(n_rows=250)

    with caplog.at_level(logging.WARNING, logger=search_workflow.__name__):
        rows = run_search(server, query="[incident id]", batch_size=100)

    # THE FAKE SERVER REPEATS AND SKIPS ROWS, AS THE REAL ONE DOES.
    assert len(rows) == 250
    assert len({r["Incident Id"] for r in rows}) < 250
    assert "without a `sort by`" in caplog.text


def test_a_single_page_without_a_sort_is_not_reported(caplog: pytest.LogCaptureFixture):
    server = UnstableOrderServer(n_rows=50)

    with caplog.at_level(logging.WARNING, logger=search_workflow.__name__):
        rows = run_search(server, query="[incident id]", batch_size=100)

    assert len({r["Incident Id"] for r in rows}) == 50
    assert "sort by" not in caplog.text


@pytest.mark.parametrize(
    "query, expected",
    [
        ("[a] [b] sort by [a]", True),
        ("[a] SORT  BY [a] descending", True),
        ("[a] [sort byte count]", False),
        ("[a] [b]", False),
    ],
)
def test_has_sort(query: str, expected: bool):
    assert search_workflow._has_sort(query) is expected
