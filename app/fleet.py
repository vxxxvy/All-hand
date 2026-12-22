"""Fleet: every open-source project and tool inside AGOS, run at once, with AGOS as the coordinator.

Why: the owner asked how many open-source parts AGOS holds and to see them all working together, managed by AGOS,
not as a list in a document. `run_all()` starts one real job on every part at the same moment (asyncio.gather), each
under its own time limit, and reports per part: did it answer, how long it took, and what it answered. Nothing here
spends a paid model or the owner's free model quota: the language models checked are the server's own (Ollama).

Parts (grouped as the owner sees them):
- services: the containers AGOS runs (PostgreSQL + pgvector, PostgREST, nginx, the sandbox with numpy/pandas/
  matplotlib, the Playwright/Chromium browser worker, SearXNG).
- libraries: what AGOS reads and writes files with (trafilatura, pypdf, pdfplumber, openpyxl, python-docx,
  python-pptx, fpdf2 + uharfbuzz, fastembed, cryptography, publicsuffixlist).
- search: the open search and data sources, through the tool gateway like an agent's call (SearXNG, DuckDuckGo,
  Wikipedia, Google News, Crossref, arXiv, GitHub, World Bank, the page reader).
- tools: the 200 jellykit tools, each with a sample input, through the same gateway.
- models: every model installed in Ollama, one short Arabic prompt each, one at a time (they share one GPU and the
  server's memory: loading all at once would push the host's other services out of memory).

The coordinator is the scheduler: the services are probed first (wave 1, a second or two), then every other group runs
in parallel (wave 2), parts inside a group run in parallel where they do not
share a scarce resource (models: one at a time; arXiv: its own 1 request / 3 s rule is enforced by its provider).
"""
from __future__ import annotations

import asyncio
import io
import os
import time


TIMEOUT_S = float(os.environ.get("AGOS_FLEET_TIMEOUT_S", "90"))
MODEL_TIMEOUT_S = float(os.environ.get("AGOS_FLEET_MODEL_TIMEOUT_S", "240"))
LAST: dict = {}  # the last fleet run (for GET /api/admin/fleet)
_LOCK = asyncio.Lock()

GROUPS_AR = {"services": "الخدمات", "libraries": "مكتبات الملفات والنصوص", "search": "البحث والبيانات المفتوحة",
             "tools": "أدوات jellykit", "models": "النماذج المحلية مفتوحة المصدر"}


def _short(x, n: int = 160) -> str:
    s = " ".join(str(x or "").split())
    return s[:n]


async def _timed(group: str, name: str, coro, timeout: float = TIMEOUT_S, project: str = "") -> dict:
    t = time.monotonic()
    try:
        ok, detail = await asyncio.wait_for(coro, timeout)
    except asyncio.TimeoutError:
        ok, detail = False, f"لم يُجب خلال {int(timeout)} ثانية"
    except Exception as e:  # noqa: BLE001  one part failing never stops the others
        ok, detail = False, f"{type(e).__name__}: {_short(e)}"
    return {"group": group, "name": name, "project": project or name, "ok": bool(ok),
            "ms": int((time.monotonic() - t) * 1000), "detail": _short(detail, 240)}


# ---------------------------------------------------------------- services
async def _db():
    from . import store
    return await store.ping(), "قراءة صف من سجل المهام عبر PostgREST"


async def _pgvector():
    from . import memory
    b = await memory.hybrid.HYBRID.ready()
    st = memory.hybrid.HYBRID.status()
    return b is not None and st.get("backend") != "off", f"الذاكرة: {st.get('backend')} · متجهات {st.get('vector')}"


async def _sandbox():
    from . import sandbox
    d = await sandbox.call("/exec", {"language": "python", "timeout_s": 60, "code":
                                     "import numpy, pandas, matplotlib, openpyxl, docx\n"
                                     "df = pandas.DataFrame({'x': numpy.arange(5)})\n"
                                     "print('numpy', numpy.__version__, 'pandas', pandas.__version__, "
                                     "'matplotlib', matplotlib.__version__, 'sum', int(df.x.sum()))"})
    out = d.get("stdout") or d.get("output") or d.get("failure") or d
    return bool(d.get("ok", d.get("exit_code") == 0)) and "sum 10" in str(out), out


async def _browser():
    """Playwright + Chromium through the tool gateway: DuckDuckGo refuses plain HTTP from this server (202), so the
    page reader must open it in the browser worker to get results."""
    from .research import browser
    if not browser.configured():
        return False, "عامل المتصفح غير مهيأ"
    ok, out = await _tool("fetch_url", {"url": "https://html.duckduckgo.com/html/?q=open+source+agents"})
    return ok and ("chromium" in out.lower() or "متصفح" in out), out


async def _gateway():
    """nginx in front of AGOS, read from outside through the page reader (the same gated path a run uses)."""
    url = os.environ.get("AGOS_PUBLIC_URL", "https://agos.waslareev.dpdns.org").rstrip("/") + "/health"
    ok, out = await _tool("fetch_url", {"url": url})
    return ok and "200" in out[:40], "nginx + Cloudflare: " + out[:120]


# ---------------------------------------------------------------- libraries
_MD = "# تقرير فحص\n\nفقرة عربية مع رقم 42.\n\n| البند | القيمة |\n|---|---|\n| أ | 1 |\n| ب | 2 |\n"


async def _formats(fmt: str):
    from . import formats
    data, info = await asyncio.to_thread(formats.build, fmt, _MD, "فحص")
    return bool(data) and bool(info), f"{len(data)} بايت · {info}"


async def _pdfplumber():
    from . import formats
    from .research import documents
    data, _ = await asyncio.to_thread(formats.build, "pdf", _MD, "فحص")
    d = await documents.parse(data, "application/pdf", "fleet.pdf")
    return bool(d.get("ok")), f"{d.get('method')} · {d.get('pages_read')} صفحة · {len(d.get('text') or '')} حرف"


async def _trafilatura():
    from .research import documents
    html = ("<html><head><title>t</title></head><body><nav>قائمة</nav><article><h1>عنوان</h1><p>"
            + "هذا نص المقال الرئيسي الذي يجب أن يستخرجه trafilatura من الصفحة. " * 6 + "</p></article></body></html>")
    txt = await documents.main_text(html.encode())
    return bool(txt and "المقال الرئيسي" in txt), f"{len(txt or '')} حرف من نص الصفحة"


async def _xlsx_reader():
    from . import formats
    from .research import documents
    data, _ = await asyncio.to_thread(formats.build, "xlsx", _MD, "فحص")
    d = await documents.parse(data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "f.xlsx")
    return bool(d.get("ok")), f"{d.get('method')} · جداول {len(d.get('tables') or [])}"


async def _fastembed():
    from . import memory_hybrid
    v = await memory_hybrid.embed(["قهوة مختصة في جدة", "specialty coffee in Jeddah"])
    if not v:
        return False, "النموذج غير محمّل"
    return len(v) == 2 and len(v[0]) > 0, f"متجهان بطول {len(v[0])} · تشابه {memory_hybrid.cosine(v[0], v[1]):.2f}"


async def _crypto():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    k = Ed25519PrivateKey.generate()
    sig = k.sign(b"agos")
    k.public_key().verify(sig, b"agos")
    return True, "توقيع Ed25519 وتحقق منه"


async def _psl():
    from .research import domains
    d = domains.registrable("www.news.example.com.sa")
    return d == "example.com.sa", f"النطاق المسجل: {d}"


async def _harfbuzz():
    import uharfbuzz as hb
    from . import formats
    font = formats.pdf_font()
    if not font:
        return False, "لا يوجد خط عربي"
    blob = hb.Blob.from_file_path(font)
    buf = hb.Buffer()
    buf.add_str("مرحبا")
    buf.guess_segment_properties()
    hb.shape(hb.Font(hb.Face(blob)), buf, {})
    return len(buf.glyph_infos) > 0, f"تشكيل عربي: {len(buf.glyph_infos)} حرفًا مرسومًا ({buf.direction})"


# ---------------------------------------------------------------- search (through the tool gateway)
async def _tool(name: str, args, must: str = ""):
    from . import tool_contract, tool_registry as tr
    out = await tr.call(name, args, set(tr.all_tools()))
    s = str(out or "")
    ok = bool(s.strip()) and not s.startswith(("خطأ", tool_contract.ERROR_MARK)) and (not must or must.lower() in s.lower())
    return ok, s


def _provider_rows(before: dict, kinds: set[str]) -> list[dict]:
    """Per search provider: what the gateway's calls above really did (requests, results, errors since `before`)."""
    from . import tools
    rows = []
    for p in tools.registry.health():
        if p.get("kind") not in kinds:
            continue
        b = before.get(p["name"], {})
        req = p.get("requests", 0) - b.get("requests", 0)
        res = p.get("results", 0) - b.get("results", 0)
        err = p.get("errors", 0) - b.get("errors", 0)
        if not req:
            continue  # not called by the jobs above (e.g. a commercial provider with no key): not part of the fleet run
        rows.append({"group": "search", "name": p["name"], "project": p["name"], "ok": res > 0,
                     "ms": 0, "detail": f"طلبات {req} · نتائج {res} · أخطاء {err} · الحالة {p.get('state')}"
                     + (f" · {_short(p.get('last_error'), 80)}" if err and p.get("last_error") else "")})
    return rows


async def _search_group() -> list[dict]:
    from . import tools
    before = {p["name"]: p for p in tools.registry.health()}
    jobs = [
        _timed("search", "web_search", _tool("web_search", {"query": "open source AI agent framework"}), project="بحث الويب (كل المزودين معًا)"),
        _timed("search", "research_sources:academic", _tool("research_sources", {"query": "academic: specialty coffee roasting"}), project="Crossref + arXiv"),
        _timed("search", "research_sources:code", _tool("research_sources", {"query": "code: fastapi pgvector"}), project="GitHub"),
        _timed("search", "world_bank", _tool("world_bank", {"query": "SAU SP.POP.TOTL"}), project="World Bank"),
        _timed("search", "fetch_url", _tool("fetch_url", {"url": "https://en.wikipedia.org/wiki/Jeddah"}, "Jeddah"), project="قارئ الصفحات (httpx + trafilatura)"),
    ]
    rows = list(await asyncio.gather(*jobs))
    return rows + _provider_rows(before, {"web", "news", "encyclopedia", "academic", "code"})


# ---------------------------------------------------------------- jellykit (200 tools)
async def _jellykit_group() -> list[dict]:
    from . import jellykit, tool_contract, tool_registry as tr
    from .jellykit import samples
    allowed = set(tr.all_tools())
    sem = asyncio.Semaphore(8)

    async def one(n: str) -> dict:
        async with sem:
            async def go():
                out = str(await tr.call(n, samples.args_for(n, jellykit.schema(n)), allowed) or "")
                return bool(out.strip()) and not out.startswith(("خطأ", tool_contract.ERROR_MARK)), out
            return await _timed("tools", n, go(), 30)
    return list(await asyncio.gather(*[one(n) for n in sorted(jellykit.JK_TOOLS)]))


# ---------------------------------------------------------------- local open-source models (Ollama)
async def _models_group() -> list[dict]:
    from . import llm, providers
    local = (os.environ.get("LOCAL_LLM_URL") or "").rstrip("/")
    tags = await providers.local_models()
    if not local or not tags:
        return [{"group": "models", "name": "ollama", "project": "Ollama", "ok": False, "ms": 0,
                 "detail": "LOCAL_LLM_URL غير مهيأ" if not local else "لا توجد نماذج مثبتة أو Ollama لا يجيب"}]
    keep = (os.environ.get("LOCAL_LLM_MODEL") or "").split(":")[0]
    rows = []
    for m in tags:  # one at a time: one GPU, shared memory (see module doc)
        name = m["name"]

        async def ask(name=name):
            c = llm.LLM(llm.LLMConfig(provider="local", base_url=local, model=name, concurrency=1), timeout=MODEL_TIMEOUT_S)
            try:
                t = time.monotonic()
                txt = (await c.chat([{"role": "user", "content": "أجب بكلمة واحدة: ما عاصمة السعودية؟"}],
                                    temperature=0, max_tokens=12)).strip()
                return bool(txt), f"«{_short(txt, 60)}» · {time.monotonic() - t:.1f} ث"
            finally:
                await c.close()
                if name.split(":")[0] != keep:
                    await providers.unload_local(name)  # free its memory before the next model loads
        rows.append(await _timed("models", name, ask(), MODEL_TIMEOUT_S, project=f"{name} ({m.get('parameter_size') or ''})"))
    return rows


# ---------------------------------------------------------------- the coordinator
async def run_all(include_models: bool = True) -> dict:
    """Run every part at once; one fleet run at a time (a second request waits for the first and returns it)."""
    if _LOCK.locked():
        async with _LOCK:
            return LAST
    async with _LOCK:
        t0 = time.time()
        services = [
            _timed("services", "postgres+postgrest", _db(), project="PostgreSQL + PostgREST"),
            _timed("services", "pgvector", _pgvector(), project="pgvector (الذاكرة)"),
            _timed("services", "sandbox", _sandbox(), project="بيئة التشغيل: numpy + pandas + matplotlib"),
            _timed("services", "browser", _browser(), project="Playwright + Chromium"),
            _timed("services", "gateway", _gateway(), project="nginx (البوابة)"),
        ]
        libraries = [
            _timed("libraries", "python-docx", _formats("docx"), project="python-docx"),
            _timed("libraries", "openpyxl", _formats("xlsx"), project="openpyxl"),
            _timed("libraries", "python-pptx", _formats("pptx"), project="python-pptx"),
            _timed("libraries", "fpdf2+pypdf", _formats("pdf"), project="fpdf2 + pypdf"),
            _timed("libraries", "pdfplumber", _pdfplumber(), project="pdfplumber (قراءة PDF)"),
            _timed("libraries", "openpyxl-reader", _xlsx_reader(), project="قارئ Excel"),
            _timed("libraries", "trafilatura", _trafilatura(), project="trafilatura"),
            _timed("libraries", "fastembed", _fastembed(), 180, project="fastembed (متجهات الذاكرة)"),
            _timed("libraries", "uharfbuzz", _harfbuzz(), project="uharfbuzz (تشكيل العربية)"),
            _timed("libraries", "cryptography", _crypto(), project="cryptography"),
            _timed("libraries", "publicsuffixlist", _psl(), project="publicsuffixlist"),
        ]
        # wave 1: the services answer in well under a second each; probing them first keeps their time limits honest
        # (the 200 tool calls in wave 2 do synchronous log and receipt writes that would otherwise delay these replies)
        first = await asyncio.gather(*services)
        groups = await asyncio.gather(asyncio.gather(*libraries), _search_group(),
                                      _jellykit_group(), _models_group() if include_models else _none())
        rows = list(first) + [r for g in groups for r in g]
        summary = {}
        for r in rows:
            s = summary.setdefault(r["group"], {"total": 0, "ok": 0, "name": GROUPS_AR.get(r["group"], r["group"])})
            s["total"] += 1
            s["ok"] += int(r["ok"])
        LAST.clear()
        LAST.update({"at": t0, "seconds": round(time.time() - t0, 1), "total": len(rows),
                     "ok": sum(1 for r in rows if r["ok"]), "groups": summary, "parts": rows})
        return LAST


async def _none() -> list:
    return []
