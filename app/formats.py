"""The run's report as a real office file: Word (.docx), Excel (.xlsx), PowerPoint (.pptx), PDF or CSV.

Every file is built from the same Markdown the run delivered (or the rebuilt report), then opened again with a reader
library before it is served (`build()` checks it), so a broken file is never handed out as a success.

- docx: headings, paragraphs, bullet lists and tables, right-to-left paragraphs for Arabic.
- xlsx: one sheet with the report text, one sheet per Markdown table (numbers stored as numbers), right-to-left sheets.
- pptx: a title slide, then one slide per section (bullets, or the section's first table).
- pdf : needs an Arabic-capable TrueType font on the server (Amiri / Noto Naskh / Noto Sans Arabic, or AGOS_PDF_FONT);
        Arabic is shaped with HarfBuzz. Without such a font the PDF format is reported unavailable, never faked.
- csv : the report's tables (first table, or all tables one after another), UTF-8 with BOM for Excel.
"""
from __future__ import annotations

import csv
import glob
import io
import os
import re

FORMATS = {
    "md": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "csv": "text/csv; charset=utf-8",
}
_AR = re.compile(r"[\u0600-\u06FF]")
_NUM = re.compile(r"^-?[\d,]*\.?\d+%?$")
FONT_GLOBS = ("/usr/share/fonts/**/Amiri-Regular.ttf", "/usr/share/fonts/**/NotoNaskhArabic-Regular.ttf",
              "/usr/share/fonts/**/NotoSansArabic-Regular.ttf")


class FormatError(Exception):
    pass


# ------------------------------------------------------------------ Markdown -> blocks
def blocks(md: str) -> list[dict]:
    """Headings, paragraphs, bullets, tables and code from Markdown (enough for the reports AGOS writes)."""
    out: list[dict] = []
    lines = (md or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        ln = lines[i].rstrip()
        s = ln.strip()
        if not s:
            i += 1
            continue
        if s.startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            out.append({"t": "code", "text": "\n".join(lines[i + 1:j])})
            i = j + 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            out.append({"t": "h", "level": len(m.group(1)), "text": inline(m.group(2))})
            i += 1
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            rows = [_cells(s)]
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                rows.append(_cells(lines[j].strip()))
                j += 1
            width = max(len(r) for r in rows)
            out.append({"t": "table", "rows": [r + [""] * (width - len(r)) for r in rows]})
            i = j
            continue
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", ln)
        if m:
            items = []
            while i < len(lines) and re.match(r"^\s*(?:[-*+]|\d+[.)])\s+", lines[i]):
                items.append(inline(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", lines[i])))
                i += 1
            out.append({"t": "list", "items": items})
            continue
        if re.match(r"^-{3,}$|^\*{3,}$", s):
            i += 1
            continue
        para = [s]
        i += 1
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,6}\s|\||```|\s*(?:[-*+]|\d+[.)])\s)", lines[i]):
            para.append(lines[i].strip())
            i += 1
        out.append({"t": "p", "text": inline(" ".join(para))})
    return out


def _cells(row: str) -> list[str]:
    row = row.strip().strip("|")
    return [inline(c.strip()) for c in re.split(r"(?<!\\)\|", row)]


def inline(s: str) -> str:
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", s)
    s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = s.replace("\\|", "|")
    return s.strip()


def _rtl(text: str) -> bool:
    return bool(_AR.search(text or ""))


def _num(v: str):
    t = (v or "").strip()
    if not _NUM.match(t):
        return v
    try:
        if t.endswith("%"):
            return float(t[:-1].replace(",", "")) / 100
        f = float(t.replace(",", ""))
        return int(f) if f.is_integer() and "." not in t else f
    except ValueError:
        return v


def title_of(md: str, fallback: str) -> str:
    for b in blocks(md):
        if b["t"] == "h":
            return b["text"][:150]
    return fallback


# ------------------------------------------------------------------ writers
def to_docx(md: str, title: str) -> bytes:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    doc = Document()
    doc.core_properties.title = title[:200]

    def rtl(par, text):
        if _rtl(text):  # a w:bidi paragraph starts at the right by itself (jc=right would flip it to the left)
            ppr = par._p.get_or_add_pPr()
            ppr.append(OxmlElement("w:bidi"))
            for run in par.runs:
                rpr = run._r.get_or_add_rPr()
                rpr.append(OxmlElement("w:rtl"))
        return par

    for b in blocks(md):
        if b["t"] == "h":
            rtl(doc.add_heading(b["text"], level=min(b["level"], 4)), b["text"])
        elif b["t"] == "p":
            rtl(doc.add_paragraph(b["text"]), b["text"])
        elif b["t"] == "list":
            for it in b["items"]:  # Arabic bullets drawn by hand: Word's list numbering ignores w:bidi in some readers
                rtl(doc.add_paragraph("• " + it), it) if _rtl(it) else doc.add_paragraph(it, style="List Bullet")
        elif b["t"] == "code":
            p = doc.add_paragraph()
            r = p.add_run(b["text"])
            r.font.name = "Courier New"
        elif b["t"] == "table":
            rows = b["rows"]
            t = doc.add_table(rows=len(rows), cols=len(rows[0]))
            t.style = "Table Grid"
            rtl_t = any(_rtl(c) for r in rows for c in r)  # right-to-left: first column drawn on the right
            for ri, row in enumerate(rows):
                for ci, val in enumerate(row[::-1] if rtl_t else row):
                    cell = t.cell(ri, ci)
                    cell.text = val
                    for par in cell.paragraphs:
                        rtl(par, val)
                        if ri == 0:
                            for run in par.runs:
                                run.bold = True
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def to_xlsx(md: str, title: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = "التقرير"
    ws.sheet_view.rightToLeft = _rtl(md)
    ws.column_dimensions["A"].width = 120
    r = 1
    tables = []
    for b in blocks(md):
        if b["t"] == "h":
            ws.cell(r, 1, b["text"]).font = Font(bold=True, size=14 if b["level"] <= 2 else 12)
        elif b["t"] == "p":
            ws.cell(r, 1, b["text"]).alignment = Alignment(wrap_text=True, vertical="top")
        elif b["t"] == "list":
            for it in b["items"]:
                ws.cell(r, 1, "• " + it).alignment = Alignment(wrap_text=True)
                r += 1
            continue
        elif b["t"] == "code":
            ws.cell(r, 1, b["text"][:32000])
        elif b["t"] == "table":
            tables.append(b["rows"])
            ws.cell(r, 1, f"(الجدول {len(tables)} في ورقة مستقلة)").font = Font(italic=True)
        r += 1
    for n, rows in enumerate(tables, 1):
        t = wb.create_sheet(f"جدول {n}"[:31])
        t.sheet_view.rightToLeft = any(_rtl(c) for row in rows for c in row)
        for ri, row in enumerate(rows, 1):
            for ci, val in enumerate(row, 1):
                c = t.cell(ri, ci, val if ri == 1 else _num(val))
                if ri == 1:
                    c.font = Font(bold=True)
        for ci in range(1, len(rows[0]) + 1):
            t.column_dimensions[t.cell(1, ci).column_letter].width = 24
    wb.properties.title = title[:200]
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_pptx(md: str, title: str) -> bytes:
    from pptx import Presentation
    from pptx.enum.text import PP_ALIGN
    from pptx.util import Inches, Pt

    prs = Presentation()  # 10 x 7.5 in: the default layouts' placeholders are placed for this size
    rtl_doc = _rtl(md)
    align = PP_ALIGN.RIGHT if rtl_doc else PP_ALIGN.LEFT

    def para_dir(p):
        if rtl_doc:
            p._p.get_or_add_pPr().set("rtl", "1")
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = title[:150]
    s.placeholders[1].text = "تقرير AGOS"
    sections: list[dict] = []
    cur = None
    for b in blocks(md):
        if b["t"] == "h" and b["level"] <= 2:
            cur = {"title": b["text"], "lines": [], "table": None}
            sections.append(cur)
            continue
        if cur is None:
            cur = {"title": title, "lines": [], "table": None}
            sections.append(cur)
        if b["t"] == "h":
            cur["lines"].append(b["text"])
        elif b["t"] == "p":
            cur["lines"].append(b["text"])
        elif b["t"] == "list":
            cur["lines"].extend(b["items"])
        elif b["t"] == "table" and cur["table"] is None:
            cur["table"] = b["rows"]
    for sec in sections[:40]:
        lines = [x if len(x) <= 220 else x[:217] + "..." for x in sec["lines"]]
        chunks = [lines[i:i + 7] for i in range(0, len(lines), 7)] or [[]]
        for n, chunk in enumerate(chunks[:4]):
            sl = prs.slides.add_slide(prs.slide_layouts[5])  # title only
            sl.shapes.title.text = sec["title"][:120] + (f" ({n + 1})" if len(chunks) > 1 else "")
            sl.shapes.title.text_frame.paragraphs[0].alignment = align
            para_dir(sl.shapes.title.text_frame.paragraphs[0])
            if chunk:
                box = sl.shapes.add_textbox(Inches(0.5), Inches(1.6), Inches(9.0), Inches(5.4))
                tf = box.text_frame
                tf.word_wrap = True
                for k, line in enumerate(chunk):
                    p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
                    p.text = "• " + line
                    p.alignment = align
                    p.font.size = Pt(18)
                    para_dir(p)
        if sec["table"]:
            rows = sec["table"][:12]
            cols = min(len(rows[0]), 8)
            sl = prs.slides.add_slide(prs.slide_layouts[5])
            sl.shapes.title.text = sec["title"][:120]
            gt = sl.shapes.add_table(len(rows), cols, Inches(0.4), Inches(1.6), Inches(9.2), Inches(0.4) * len(rows)).table
            for ri, row in enumerate(rows):
                vals = row[:cols][::-1] if rtl_doc else row[:cols]  # right-to-left: first column on the right
                for ci in range(cols):
                    cell = gt.cell(ri, ci)
                    cell.text = vals[ci][:80]
                    for p in cell.text_frame.paragraphs:
                        p.alignment = align
                        p.font.size = Pt(12)
                        para_dir(p)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def pdf_font() -> str | None:
    env = os.environ.get("AGOS_PDF_FONT")
    if env and os.path.isfile(env):
        return env
    for g in FONT_GLOBS:
        hits = sorted(glob.glob(g, recursive=True))
        if hits:
            return hits[0]
    return None


def to_pdf(md: str, title: str) -> bytes:
    from fpdf import FPDF
    from fpdf.fonts import FontFace

    font = pdf_font()
    if not font:
        raise FormatError("pdf_font_missing")
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=15)
    pdf.add_font("body", "", font)
    pdf.set_text_shaping(True)
    pdf.set_title(title[:200])
    pdf.add_page()
    w = pdf.w - pdf.l_margin - pdf.r_margin

    def para(text: str, size: float = 11, gap: float = 2):
        pdf.set_font("body", size=size)
        pdf.multi_cell(w, size * 0.55, text, align="R" if _rtl(text) else "L", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(gap)

    for b in blocks(md):
        if b["t"] == "h":
            para(b["text"], {1: 18, 2: 15, 3: 13}.get(b["level"], 12), 3)
        elif b["t"] == "p":
            para(b["text"])
        elif b["t"] == "list":
            for it in b["items"]:
                para("• " + it, gap=1)
        elif b["t"] == "code":
            para(b["text"], 9)
        elif b["t"] == "table":
            rows = b["rows"]
            cols = len(rows[0])
            rtl = any(_rtl(c) for r in rows for c in r)
            pdf.set_font("body", size=9)
            with pdf.table(col_widths=[w / cols] * cols, text_align="RIGHT" if rtl else "LEFT", line_height=5,
                           headings_style=FontFace(emphasis="", fill_color=(235, 235, 235))) as t:
                for row in rows:
                    r = t.row()
                    for val in (reversed(row) if rtl else row):
                        r.cell(val[:300])
            pdf.ln(3)
    return bytes(pdf.output())


def to_csv(md: str, title: str) -> bytes:
    tables = [b["rows"] for b in blocks(md) if b["t"] == "table"]
    if not tables:
        raise FormatError("no_tables")
    buf = io.StringIO()
    w = csv.writer(buf)
    for n, rows in enumerate(tables):
        if n:
            w.writerow([])
        w.writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


WRITERS = {"docx": to_docx, "xlsx": to_xlsx, "pptx": to_pptx, "pdf": to_pdf, "csv": to_csv}


def check(fmt: str, data: bytes) -> dict:
    """Open the file again with a reader; returns what was found inside. Raises FormatError if it does not open."""
    try:
        if fmt == "docx":
            from docx import Document
            d = Document(io.BytesIO(data))
            return {"paragraphs": len(d.paragraphs), "tables": len(d.tables)}
        if fmt == "xlsx":
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data))
            return {"sheets": wb.sheetnames}
        if fmt == "pptx":
            from pptx import Presentation
            return {"slides": len(Presentation(io.BytesIO(data)).slides)}
        if fmt == "pdf":
            from pypdf import PdfReader
            r = PdfReader(io.BytesIO(data))
            return {"pages": len(r.pages), "chars": sum(len(p.extract_text() or "") for p in r.pages[:3])}
        if fmt == "csv":
            rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
            return {"rows": len(rows)}
    except FormatError:
        raise
    except Exception as e:  # noqa: BLE001 - any reader failure means the file is not good
        raise FormatError("unreadable:" + type(e).__name__) from e
    raise FormatError("bad_format")


def build(fmt: str, md: str, title: str) -> tuple[bytes, dict]:
    if fmt not in WRITERS:
        raise FormatError("bad_format")
    data = WRITERS[fmt](md, title)
    info = check(fmt, data)
    if fmt == "pdf" and not info.get("pages"):
        raise FormatError("unreadable:empty")
    return data, info


def available() -> dict:
    return {"md": True, "docx": True, "xlsx": True, "pptx": True, "csv": True, "pdf": bool(pdf_font())}
