"""Report files: every format is a real file that its reader opens, with the report's content inside."""
import csv
import io
import os

import pytest

from app import formats

MD = """# دراسة سوق القهوة في جدة

ملخص: السوق **واعد**. [المصدر](https://example.org/a)

## الأرقام
- السكان 4.7 مليون
- الميزانية 300,000 ريال

| البند | القيمة | النسبة |
|---|---|---|
| الإيجار | 120,000 | 40% |
| Marketing | 30000 | 10% |

## التوصيات
1. ابدأ صغيرًا
"""
AMIRI = "/tmp/amiri/Amiri-1.000/Amiri-Regular.ttf"


def test_blocks_parse_headings_lists_tables():
    b = formats.blocks(MD)
    kinds = [x["t"] for x in b]
    assert kinds == ["h", "p", "h", "list", "table", "h", "list"]
    assert b[1]["text"] == "ملخص: السوق واعد. المصدر (https://example.org/a)"
    assert b[4]["rows"][0] == ["البند", "القيمة", "النسبة"] and len(b[4]["rows"]) == 3


def test_docx_opens_with_text_and_table():
    from docx import Document
    data, info = formats.build("docx", MD, "t")
    d = Document(io.BytesIO(data))
    assert "دراسة سوق القهوة في جدة" in [p.text for p in d.paragraphs]
    assert info["tables"] == 1 and d.tables[0].cell(1, 2).text == "الإيجار"  # right-to-left: first column on the right


def test_xlsx_numbers_are_numbers():
    from openpyxl import load_workbook
    data, info = formats.build("xlsx", MD, "t")
    wb = load_workbook(io.BytesIO(data))
    assert info["sheets"] == ["التقرير", "جدول 1"]
    t = wb["جدول 1"]
    assert t["B2"].value == 120000 and t["C2"].value == pytest.approx(0.4) and t["A3"].value == "Marketing"
    assert wb["التقرير"].sheet_view.rightToLeft


def test_pptx_has_title_and_section_slides():
    from pptx import Presentation
    data, info = formats.build("pptx", MD, "دراسة")
    p = Presentation(io.BytesIO(data))
    titles = [s.shapes.title.text for s in p.slides]
    assert titles[0] == "دراسة" and "الأرقام" in titles and "التوصيات" in titles and info["slides"] == len(titles)


def test_csv_tables_with_bom():
    data, info = formats.build("csv", MD, "t")
    assert data.startswith("\ufeff".encode())
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows[0] == ["البند", "القيمة", "النسبة"] and info["rows"] == 3
    with pytest.raises(formats.FormatError):
        formats.build("csv", "# بلا جداول", "t")


def test_pdf_needs_an_arabic_font(monkeypatch):
    monkeypatch.setenv("AGOS_PDF_FONT", "/nonexistent.ttf")
    monkeypatch.setattr(formats, "FONT_GLOBS", ())
    assert formats.available()["pdf"] is False
    with pytest.raises(formats.FormatError, match="pdf_font_missing"):
        formats.build("pdf", MD, "t")


def test_pdf_opens_and_keeps_text(monkeypatch):
    font = AMIRI if os.path.isfile(AMIRI) else formats.pdf_font()
    if not font:
        pytest.skip("no Arabic font installed")
    monkeypatch.setenv("AGOS_PDF_FONT", font)
    data, info = formats.build("pdf", MD, "t")
    assert data.startswith(b"%PDF") and info["pages"] >= 1 and info["chars"] > 50


def test_export_endpoint_serves_each_format(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main, store

    async def load(run_id):
        return {"id": run_id, "owner": main._owner("k" * 30), "goal": "قهوة", "status": "done", "result": MD,
                "files": [], "deliverable": "", "tasks": {}, "events": []}

    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "load_checked", load)  # the API reads through load_checked (F4: unreadable != missing)
    monkeypatch.setattr(main.store, "load", load)
    c = TestClient(main.app)
    h = {"x-client-key": "k" * 30}
    for fmt in ("md", "docx", "xlsx", "pptx", "csv"):
        r = c.get("/api/runs/abc123def456/export", params={"format": fmt}, headers=h)
        assert r.status_code == 200, (fmt, r.text)
        assert r.headers["content-type"].startswith(formats.FORMATS[fmt].split(";")[0])
        assert f'.{fmt}"' in r.headers["content-disposition"]
    assert c.get("/api/runs/abc123def456/export", params={"format": "exe"}, headers=h).status_code == 400
    assert c.get("/api/runs/abc123def456/export", params={"format": "docx"}, headers={"x-client-key": "z" * 30}).status_code == 404
