"""P21-02 tests: text range locations, dataset counts, and CSV upload (D126)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mesa_client import AsyncMesaV4Client
from tests.test_p1803_citation_span_and_text import _drain_work
from tests.test_p1803_citation_span_and_text import span_runtime as span_runtime

FIXTURES = Path(__file__).parent / "fixtures" / "document_upload"
SCOPE = {"tenant_id": "t1", "workspace_id": "ws1", "dataset_id": "ds1"}


async def _upload(client, name: str, raw: bytes, *, document_id: str) -> dict:
    resp = await client.post(
        "/v4/documents/upload",
        data={
            **SCOPE,
            "document_id": document_id,
            "title": f"Doc {document_id}",
            "source_ref": f"file://{name}",
        },
        files={"file": (name, raw)},
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# D126(1) & (3): /v4/documents/{id}/text returns locations for PDF, XLSX, CSV
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_document_text_locations_for_pdf_range(span_runtime) -> None:
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        await _upload(
            owner,
            "sample.pdf",
            (FIXTURES / "sample.pdf").read_bytes(),
            document_id="doc-pdf-loc",
        )
        await _drain_work(env["dao"])

        full = await reader.get("/v4/documents/doc-pdf-loc/text", params=SCOPE)
        assert full.status_code == 200, full.text
        body = full.json()
        locs = body["locations"]
        assert len(locs) == 2
        assert locs[0]["page"] == 1
        assert locs[0]["sheet"] is None
        assert locs[0]["row_start"] is None
        assert locs[0]["row_end"] is None
        assert locs[0]["start"] == 0
        assert locs[1]["page"] == 3
        assert locs[1]["start"] == locs[0]["end"]
        assert locs[1]["end"] == body["total_length"]

        # Slice spanning the boundary between page 1 and page 3
        boundary = locs[0]["end"]
        sliced = await reader.get(
            "/v4/documents/doc-pdf-loc/text",
            params={**SCOPE, "start": boundary - 10, "end": boundary + 15},
        )
        assert sliced.status_code == 200, sliced.text
        s_body = sliced.json()
        assert s_body["locations"] == [
            {
                "start": boundary - 10,
                "end": boundary,
                "page": 1,
                "sheet": None,
                "row_start": None,
                "row_end": None,
            },
            {
                "start": boundary,
                "end": boundary + 15,
                "page": 3,
                "sheet": None,
                "row_start": None,
                "row_end": None,
            },
        ]

        # Single-page slice strictly inside page 3
        p3 = await reader.get(
            "/v4/documents/doc-pdf-loc/text",
            params={**SCOPE, "start": boundary + 2, "end": boundary + 20},
        )
        assert p3.status_code == 200, p3.text
        assert p3.json()["locations"] == [
            {
                "start": boundary + 2,
                "end": boundary + 20,
                "page": 3,
                "sheet": None,
                "row_start": None,
                "row_end": None,
            }
        ]

        # Empty slice -> empty locations
        empty = await reader.get(
            "/v4/documents/doc-pdf-loc/text",
            params={**SCOPE, "start": 10, "end": 10},
        )
        assert empty.status_code == 200, empty.text
        assert empty.json()["locations"] == []


@pytest.mark.asyncio
async def test_document_text_locations_for_xlsx_range(span_runtime) -> None:
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        await _upload(
            owner,
            "sample.xlsx",
            (FIXTURES / "sample.xlsx").read_bytes(),
            document_id="doc-xlsx-loc",
        )
        await _drain_work(env["dao"])

        full = await reader.get("/v4/documents/doc-xlsx-loc/text", params=SCOPE)
        assert full.status_code == 200, full.text
        body = full.json()
        locs = body["locations"]
        assert [(loc["sheet"], loc["row_start"], loc["row_end"]) for loc in locs] == [
            ("Sipariş", 2, 2),
            ("Sipariş", 4, 4),
            ("Arşiv", 2, 2),
        ]
        assert all(loc["page"] is None for loc in locs)
        assert locs[0]["start"] == 0
        assert locs[-1]["end"] == body["total_length"]

        # Slice spanning the second Sipariş row into Arşiv row 2
        s_start = locs[1]["start"] + 3
        s_end = locs[2]["start"] + 6
        sliced = await reader.get(
            "/v4/documents/doc-xlsx-loc/text",
            params={**SCOPE, "start": s_start, "end": s_end},
        )
        assert sliced.status_code == 200, sliced.text
        assert sliced.json()["locations"] == [
            {
                "start": s_start,
                "end": locs[1]["end"],
                "page": None,
                "sheet": "Sipariş",
                "row_start": 4,
                "row_end": 4,
            },
            {
                "start": locs[2]["start"],
                "end": s_end,
                "page": None,
                "sheet": "Arşiv",
                "row_start": 2,
                "row_end": 2,
            },
        ]


@pytest.mark.asyncio
async def test_csv_upload_locations_search_and_validation(span_runtime) -> None:
    csv_bytes = (
        "\ufeffItem,Quantity,Note\n"
        "Copper,10,First batch\n"
        "\n"
        "Quartz,42,Heliotrope reserve\n"
        "Zircon,7,Final batch\n"
    ).encode("utf-8")

    semicolon_csv = b"Urun;Adet\nBakir;5\nKuvars;12\n"

    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]

        # 1. Comma CSV with BOM and blank row
        await _upload(owner, "inventory.csv", csv_bytes, document_id="doc-csv-1")
        # 2. Semicolon CSV
        await _upload(owner, "depo.csv", semicolon_csv, document_id="doc-csv-semi")
        await _drain_work(env["dao"])

        # Full text preserves headers per row block
        text_resp = await reader.get("/v4/documents/doc-csv-1/text", params=SCOPE)
        assert text_resp.status_code == 200, text_resp.text
        body = text_resp.json()
        assert body["text"] == (
            "Item: Copper\nQuantity: 10\nNote: First batch\n"
            "Item: Quartz\nQuantity: 42\nNote: Heliotrope reserve\n"
            "Item: Zircon\nQuantity: 7\nNote: Final batch"
        )
        locs = body["locations"]
        assert [(loc["sheet"], loc["row_start"], loc["row_end"]) for loc in locs] == [
            ("inventory", 2, 2),
            ("inventory", 4, 4),
            ("inventory", 5, 5),
        ]
        assert all(loc["page"] is None for loc in locs)

        # Sub-range slice covering only row 4
        r4 = locs[1]
        sliced = await reader.get(
            "/v4/documents/doc-csv-1/text",
            params={**SCOPE, "start": r4["start"], "end": r4["end"]},
        )
        assert sliced.status_code == 200, sliced.text
        assert sliced.json()["locations"] == [r4]
        assert "Heliotrope reserve" in sliced.json()["text"]

        # Search returns sheet + row_start + row_end for CSV
        search = await reader.post(
            "/v4/memory/search",
            json={
                "tenant_id": "t1",
                "workspace_id": "ws1",
                "dataset_ids": ["ds1"],
                "document_ids": ["doc-csv-1"],
                "query": "Heliotrope reserve",
            },
        )
        assert search.status_code == 200, search.text
        hit = search.json()["results"][0]
        assert hit["sheet"] == "inventory"
        assert hit["row_start"] == 2
        assert hit["row_end"] == 5

        # Semicolon CSV parsed cleanly
        semi_text = await reader.get("/v4/documents/doc-csv-semi/text", params=SCOPE)
        assert semi_text.status_code == 200, semi_text.text
        assert "Urun: Kuvars\nAdet: 12" in semi_text.json()["text"]
        assert semi_text.json()["locations"][1]["sheet"] == "depo"
        assert semi_text.json()["locations"][1]["row_start"] == 3

        # Header-only CSV rejected with 422
        empty_csv = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "doc-csv-empty",
                "title": "Empty CSV",
                "source_ref": "file://empty.csv",
            },
            files={"file": ("empty.csv", b"ColA,ColB\n")},
        )
        assert empty_csv.status_code == 422
        assert "no data rows" in empty_csv.json()["detail"]

        # Invalid UTF-8 CSV rejected with 422
        bad_utf8 = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "doc-csv-bad",
                "title": "Bad CSV",
                "source_ref": "file://bad.csv",
            },
            files={"file": ("bad.csv", b"ColA,ColB\n\xff,\xfe\n")},
        )
        assert bad_utf8.status_code == 422
        assert "invalid text encoding" in bad_utf8.json()["detail"]

        # Extracted text > 5 MB rejected with 413
        row = "A" * 100 + "," + "B" * 100 + "\n"
        huge_csv = ("H1,H2\n" + row * 26_000).encode("utf-8")
        too_large = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "doc-csv-huge",
                "title": "Huge CSV",
                "source_ref": "file://huge.csv",
            },
            files={"file": ("huge.csv", huge_csv)},
        )
        assert too_large.status_code == 413

        # Plain TXT returns empty locations list
        await _upload(owner, "plain.txt", b"Just plain text.", document_id="doc-txt-loc")
        await _drain_work(env["dao"])
        txt_resp = await reader.get("/v4/documents/doc-txt-loc/text", params=SCOPE)
        assert txt_resp.status_code == 200
        assert txt_resp.json()["locations"] == []


# ---------------------------------------------------------------------------
# D126(2): GET /v4/catalog/datasets returns document_count and not_ready_count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_datasets_counts_match_live_list_and_sdk(span_runtime, tmp_path) -> None:
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]

        async def _ds_counts() -> tuple[int, int]:
            resp = await reader.get(
                "/v4/catalog/datasets",
                params={"tenant_id": "t1", "workspace_id": "ws1"},
            )
            assert resp.status_code == 200, resp.text
            datasets = {d["dataset_id"]: d for d in resp.json()["datasets"]}
            ds = datasets["ds1"]
            return ds["document_count"], ds["not_ready_count"]

        async def _live_non_purged_count() -> int:
            resp = await reader.get("/v4/catalog/documents", params=SCOPE)
            assert resp.status_code == 200, resp.text
            return sum(
                1 for d in resp.json()["documents"] if d["status"] != "PURGED"
            )

        # 1. Empty dataset
        assert await _ds_counts() == (0, 0)
        assert await _live_non_purged_count() == 0

        # 2. Admit 2 documents (both PENDING -> both not ready)
        await _upload(owner, "a.txt", b"Document alpha content.", document_id="doc-a")
        await _upload(owner, "b.txt", b"Document beta content.", document_id="doc-b")
        assert await _ds_counts() == (2, 2)
        assert await _live_non_purged_count() == 2

        # 3. Drain work -> both ACTIVE (ready)
        await _drain_work(env["dao"])
        assert await _ds_counts() == (2, 0)
        assert await _live_non_purged_count() == 2

        # 4. Upload a new PENDING revision of doc-a -> 1 not ready
        await _upload(
            owner, "a-v2.txt", b"Document alpha revision two.", document_id="doc-a"
        )
        assert await _ds_counts() == (2, 1)

        # 5. Drain rev 2 -> both ready again
        await _drain_work(env["dao"])
        assert await _ds_counts() == (2, 0)

        # 6. Purge doc-b -> excluded from document_count and not_ready_count
        purged = await owner.delete("/v4/catalog/documents/doc-b", params=SCOPE)
        assert purged.status_code in {200, 202}, purged.text
        assert await _ds_counts() == (1, 0)
        assert await _live_non_purged_count() == 1

        # 7. Verify AsyncMesaV4Client surfaces the new D126 fields directly
        csv_path = tmp_path / "sdk_test.csv"
        csv_path.write_text("Key,Val\nAlpha,1\nBeta,2\n", encoding="utf-8")
        async with AsyncMesaV4Client(base_url="http://test") as sdk_owner:
            await sdk_owner._client.aclose()
            sdk_owner._client = owner
            await sdk_owner.add_file(
                csv_path,
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                document_id="doc-sdk-csv",
                title="SDK CSV",
                source_ref="file://sdk_test.csv",
            )
            await _drain_work(env["dao"])

            ds_list = await sdk_owner.list_datasets(tenant_id="t1", workspace_id="ws1")
            ds1 = next(d for d in ds_list["datasets"] if d["dataset_id"] == "ds1")
            assert ds1["document_count"] == 2
            assert ds1["not_ready_count"] == 0

            doc_text = await sdk_owner.get_document_text(
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                document_id="doc-sdk-csv",
            )
            assert len(doc_text["locations"]) == 2
            assert doc_text["locations"][0]["sheet"] == "sdk_test"
            assert doc_text["locations"][0]["row_start"] == 2
