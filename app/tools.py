"""Real tools the agents can call. Each returns plain text (truncated) and never raises."""
from __future__ import annotations

import asyncio
import contextvars
import html
import json
import math
import ipaddress
import os
import re
import resource
import socket
import signal
import sys
import tempfile
import time
from urllib.parse import quote_plus, urlencode, urlparse, parse_qs, unquote

import httpx

from .research import extract as rx
from .research import access, documents, registry, specialized
from .research.registry import content_hash

UA = "Mozilla/5.0 (compatible; All-hand-agent/1.0; +https://github.com/reeveero-tech/All-hand)"
MAX_OUT = 6000


def _clip(s: str, n: int = MAX_OUT) -> str:
    s = s.strip()
    return s if len(s) <= n else s[:n] + f"\n...[قُطع، {len(s) - n} حرفًا إضافيًا]"


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg|head).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr)>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
    return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_BLOCKED_V6 = (ipaddress.ip_network("2002::/16"), ipaddress.ip_network("2001::/32"),  # 6to4, Teredo
               ipaddress.ip_network("64:ff9b:1::/48"))


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return _ip_is_public(ip.ipv4_mapped)
        if ip in _NAT64:
            return _ip_is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if any(ip in n for n in _BLOCKED_V6):
            return False
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                or ip.is_unspecified or not ip.is_global)


def _resolve_public(host: str) -> str | None:
    """Resolve once and return one address to connect to, or None if ANY address is non-public.
    The caller connects to this exact address, so DNS cannot be re-pointed (rebinding) between
    the check and the connection."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, ValueError):
        return None
    ips = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return None
        if not _ip_is_public(ip):
            return None
        ips.append(ip)
    return str(ips[0]) if ips else None


def _is_public_host(host: str) -> bool:
    return _resolve_public(host) is not None


BAD_URL = "خطأ: رابط غير صالح (http/https فقط)."
INTERNAL_URL = "خطأ: العناوين الداخلية/الخاصة ممنوعة."


def check_destination(url: str) -> tuple[str | None, str | None]:
    """The network guard of every fetch, for one hop: -> (address to connect to, None), or (None, the refusal).
    http/https only, a host, no credentials in the URL, and every address the host resolves to public. Blocking
    (one DNS lookup): call it in a thread from async code."""
    p = urlparse(url or "")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        return None, BAD_URL
    ip = _resolve_public(p.hostname)
    return (ip, None) if ip else (None, INTERNAL_URL)


MAX_REDIRECTS = 5
MAX_BYTES = 2_000_000
from .ports import PAGE_MARK  # noqa: E402,F401  moved to app/ports.py (same object), re-exported
TABLES_BUDGET = 2000


def fetch_meta(result: str, asked: str = "") -> dict:
    """What a fetch_url call really got, for the evidence ledger: status, failure class, page facts."""
    from .research.evidence import classify_failure
    first = (result or "").split("\n", 1)[0]
    m = re.match(r"HTTP (\d{3}) — (\S+)", first)
    page = {"url": m.group(2) if m else str(asked or "")[:500], "status": int(m.group(1)) if m else None,
            "failure": classify_failure(result)}
    pm = re.search(re.escape(PAGE_MARK) + r"([^\n]*)\]", result or "")
    if pm:
        for part in pm.group(1).split(" | "):
            k, _, v = part.partition(": ")
            key = {"الناشر": "publisher", "تاريخ النشر": "published", "جداول": "tables", "بصمة": "hash",
                   "نوع": "kind", "صفحات": "pages", "اكتمال": "completeness"}.get(k.strip())
            if key:
                page[key] = v.strip()
    return page


async def fetch_raw(url: str, timeout: float = 20.0, browser_fallback: bool = True) -> dict:
    """fetch_raw_httpx, then — when that did not give a readable page (network error or timeout, 202/403/429/503,
    or an HTML shell whose content is drawn by JavaScript) and a browser worker is configured — the same URL in a
    real Chromium (app/research/browser.py). A rendered page goes through every check a fetched one does (wall
    detection, relevance gate, evidence); it is marked via="browser". A CAPTCHA, login or MFA wall is never
    solved: it is returned as needs_human for the owner. robots.txt is never read through the browser."""
    _net_gate("fetch_raw")
    out = await fetch_raw_httpx(url, timeout)
    why = _needs_browser(out) if browser_fallback and not urlparse(url or "").path.endswith("/robots.txt") else None
    if not why:
        return out
    from .research import browser as _browser
    if not _browser.configured():
        return out
    BROWSER_STATS["attempts"] += 1
    br = await _browser.BrowserClient().render(_browser.BrowserRequest(url, action="render", wait_s=BROWSER_WAIT_S))
    note = {"reason": why, "ok": br.ok, "failure": br.failure, "needs_human": br.needs_human, "read_at": br.read_at}
    if br.ok and br.html:
        BROWSER_STATS["rendered"] += 1
        return {"ok": True, "error": None, "status": br.status or 200, "url": br.url or url,
                "ctype": "text/html; charset=utf-8", "charset": "utf-8", "body": br.html.encode("utf-8"),
                "truncated": False, "headers": {}, "via": "browser", "browser": note}
    BROWSER_STATS["needs_human" if br.needs_human else "failed"] += 1
    out = dict(out)
    out["browser"] = note
    if br.needs_human and not out["ok"]:
        out["error"] = f"خطأ: الصفحة تحتاج تدخل المالك ({br.needs_human}) — لم تُتجاوز."
    return out


BROWSER_WAIT_S = float(os.environ.get("BROWSER_WAIT_S", "12"))
BROWSER_STATS = {"attempts": 0, "rendered": 0, "failed": 0, "needs_human": 0}
_BROWSER_STATUSES = (202, 403, 429, 503)


def _needs_browser(out: dict) -> str | None:
    """Why the plain reader's answer is worth a real browser, or None. Unsafe or invalid URLs never are."""
    if not out.get("ok"):
        err = out.get("error") or ""
        if "العناوين الداخلية" in err or "رابط غير صالح" in err:
            return None
        return "timeout" if "Timeout" in err else "network_error"
    st = out.get("status") or 0
    if st in _BROWSER_STATUSES:
        return f"http_{st}"
    if 200 <= st < 300 and "html" in (out.get("ctype") or "").lower() and not out.get("truncated"):
        try:
            txt = (out.get("body") or b"").decode(out.get("charset") or "utf-8", errors="replace")
        except LookupError:
            txt = (out.get("body") or b"").decode("utf-8", errors="replace")
        if len(re.sub(r"\s+", "", _html_to_text(txt))) < 200:
            return "js_shell"  # e.g. carrefourksa.com answers an empty <body> until scripts run
    return None


async def fetch_raw_httpx(url: str, timeout: float = 20.0) -> dict:
    """The one network reader under fetch_url, the research manager and the crawler. Each hop (including
    redirects) is resolved once, checked, and the connection is pinned to the checked address. The body is
    capped at MAX_BYTES, or DOC_MAX_BYTES when the server or URL announces a document (PDF, Office).
    Returns {"ok", "error" (message, when no HTTP answer), "status", "url" (final), "ctype", "charset",
    "body" (bytes), "truncated", "headers" (retry-after, last-modified, content-length)}. Never raises."""
    _net_gate("fetch_raw_httpx")
    out = {"ok": False, "error": None, "status": None, "url": url, "ctype": "", "charset": None, "body": b"",
           "truncated": False, "headers": {}}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as c:
            for _ in range(MAX_REDIRECTS + 1):
                ip, refused = await asyncio.to_thread(check_destination, url)
                if refused:
                    return {**out, "error": refused}
                target = httpx.URL(url)
                host_header = target.host if target.port is None else f"{target.host}:{target.port}"
                req = c.build_request("GET", target.copy_with(host=ip),
                                      headers={"User-Agent": UA, "Host": host_header},
                                      extensions={"sni_hostname": target.host})
                r = await c.send(req, stream=True)
                try:
                    if r.is_redirect and r.headers.get("location"):
                        url = str(target.join(r.headers["location"]))
                        continue
                    ctype = r.headers.get("content-type", "")
                    cap = documents.DOC_MAX_BYTES if documents.is_document_hint(ctype, url) else MAX_BYTES
                    chunks, size = [], 0
                    async for chunk in r.aiter_bytes():
                        chunks.append(chunk)
                        size += len(chunk)
                        if size >= cap:
                            break
                    raw = b"".join(chunks)
                    truncated = len(raw) >= cap
                    raw = raw[:cap]
                finally:
                    await r.aclose()
                break
            else:
                return {**out, "error": "خطأ: تحويلات كثيرة."}
        hdr = {k: r.headers.get(k) for k in ("retry-after", "last-modified", "content-length") if r.headers.get(k)}
        return {**out, "ok": True, "status": r.status_code, "url": url, "ctype": ctype, "charset": r.charset_encoding,
                "body": raw, "truncated": truncated, "headers": hdr}
    except Exception as e:  # noqa: BLE001
        return {**out, "error": f"خطأ في الجلب: {type(e).__name__}: {str(e)[:200]}"}


def _status_failure(status: int | None) -> str | None:
    if status is None:
        return "network_error"
    if 200 <= status < 300:
        return None
    if status in (401, 403, 451):
        return "blocked"
    if status == 429:
        return "rate_limited"
    if status in (404, 410):
        return "not_found"
    if status >= 500:
        return "server_error"
    return f"http_{status}"


async def read_url(url: str, max_chars: int = 120_000, main_text: bool = True) -> dict:
    """Open a URL and return what was really read, as data (the research manager records it as evidence):
    {"url", "asked", "status", "failure", "error", "kind", "ctype", "method", "text", "tables" [[row]],
     "offers", "title", "publisher", "published", "modified", "lang", "hash", "pages_total", "pages_read",
     "ocr_pages", "completeness" (full|partial|needs_ocr), "notes", "retry_after", "body_text" (non-2xx bodies)}.
    `failure` is None only when readable content came out."""
    raw = await fetch_raw(url)
    rd = {"url": raw["url"], "asked": url, "status": raw["status"], "failure": None, "error": raw["error"],
          "kind": "", "ctype": raw["ctype"], "method": "", "text": "", "tables": [], "offers": [], "title": "",
          "publisher": "", "published": "", "modified": "", "lang": "", "last_modified": raw["headers"].get("last-modified", ""),
          "hash": "", "pages_total": 0, "pages_read": 0, "ocr_pages": [], "completeness": "", "notes": [],
          "retry_after": raw["headers"].get("retry-after", ""), "body_text": "", "full_text": "", "links": [], "wall": ""}
    br = raw.get("browser") or {}
    if br:
        rd["notes"].append(f"browser:{br.get('reason')}:{'ok' if br.get('ok') else br.get('failure')}")
        rd["read_at"] = br.get("read_at") or ""
    if not raw["ok"]:
        from .research.evidence import classify_failure
        rd["failure"] = classify_failure(raw["error"] or "")
        if br.get("needs_human"):
            rd.update(failure="access_wall", wall={"captcha": "challenge"}.get(br["needs_human"], br["needs_human"]))
        elif br.get("failure") == "blocked_by_site":
            rd["failure"] = "blocked"  # the site refused the plain reader and a real browser too; not worked around
        return rd
    body, ctype = raw["body"], raw["ctype"]
    s = documents.sniff(body, ctype, raw["url"])
    rd["kind"] = s["kind"]
    if s["mismatch"]:
        rd["notes"].append(s["mismatch"])
    if not 200 <= raw["status"] < 300:
        rd["failure"] = _status_failure(raw["status"])
        if s["kind"] in ("html", "text", "json", "xml"):
            txt = body.decode(raw["charset"] or "utf-8", errors="replace")
            rd["body_text"] = _html_to_text(txt) if s["kind"] == "html" else txt
        return rd
    if s["kind"] in documents.DOC_KINDS:
        if raw["truncated"]:
            rd.update(failure="too_large", method="httpx")
            return rd
        d = await documents.parse(body, ctype, raw["url"])
        rd["method"] = raw.get("via", "httpx") + "+" + (d.get("method") or s["kind"])
        rd["notes"] += list(d.get("notes") or [])
        if not d.get("ok"):
            rd["failure"] = "unreadable_document"
            rd["notes"].append(str(d.get("error") or ""))
            return rd
        meta = d.get("meta") or {}
        rd.update(text=(d.get("text") or "")[:max_chars], tables=documents.tables_to_rows(d.get("tables")),
                  title=meta.get("title", ""), published=meta.get("created", "") or meta.get("modified", ""),
                  pages_total=d.get("pages_total") or 0, pages_read=d.get("pages_read") or 0,
                  ocr_pages=d.get("ocr_pages") or [], completeness=d.get("completeness") or "full")
        if rd["completeness"] == "needs_ocr" or not (rd["text"].strip() or rd["tables"]):
            rd["failure"] = "needs_ocr" if rd["ocr_pages"] else "empty_content"
        rd["hash"] = content_hash(rd["text"] + json.dumps(rd["tables"], ensure_ascii=False))
        return rd
    if s["kind"] in ("html", "text", "json", "xml"):
        txt = body.decode(raw["charset"] or "utf-8", errors="replace")
        if s["kind"] == "html" or "html" in ctype:
            charset = raw["charset"] or "utf-8"
            marked = rx.currency_marks(txt)  # a riyal sign drawn as an icon is text «ر.س», or prices are bare numbers
            if marked != txt:
                txt, body, charset = marked, marked.encode("utf-8"), "utf-8"
            info = rx.extract(txt)
            full = _html_to_text(txt)
            if not info["offers"]:
                info["offers"] = rx.card_offers(txt, raw["url"]) or rx.listing_offers(full)
            main = await documents.main_text(body, charset) if main_text else None
            use_main = bool(main) and len(main) >= 200
            rd.update(kind="html", text=(main if use_main else full)[:max_chars], tables=info["tables"],
                      offers=info["offers"], title=info["title"], publisher=info["publisher"],
                      published=info["published"], modified=info["modified"], lang=info["lang"],
                      method=("chromium" if raw.get("via") == "browser" else "httpx") + "+" + ("trafilatura" if use_main else "html_parser"),
                      full_text=full)
            rd["hash"] = content_hash(full)
            rd["links"] = page_links(txt, raw["url"])
            gate = access.wall(txt)
            if gate:  # a 2xx answer that is really a login, CAPTCHA or paywall page: not content, not bypassed
                rd.update(failure="access_wall", wall=gate)
                return rd
        else:
            rd.update(text=txt[:max_chars], method="httpx")
            rd["hash"] = content_hash(txt)
        rd["completeness"] = "partial" if raw["truncated"] or len(rd["text"]) >= max_chars else "full"
        if len(re.sub(r"\s+", "", rd["text"])) < 40 and not rd["tables"] and not rd["offers"]:
            # an empty shell the real browser could not open either: the site refused it, it is not «empty»
            rd["failure"] = "blocked" if br.get("failure") == "blocked_by_site" else "empty_content"
        return rd
    rd["failure"] = "non_text"
    return rd


_HREF = re.compile(r"""<a\s[^>]*?href\s*=\s*["']([^"'#]+)""", re.I)


def page_links(raw_html: str, base: str, limit: int = 400) -> list[str]:
    """Absolute http(s) links of a page, in order, without duplicates (for the crawler)."""
    out, seen = [], set()
    try:
        b = httpx.URL(base)
    except Exception:  # noqa: BLE001
        return []
    for h in _HREF.findall(raw_html or ""):
        h = html.unescape(h.strip())
        if h.startswith(("mailto:", "javascript:", "tel:", "data:")):
            continue
        try:
            u = str(b.join(h))
        except Exception:  # noqa: BLE001
            continue
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            out.append(u)
            if len(out) >= limit:
                break
    return out


DOC_LABEL = {"pdf": "PDF", "docx": "Word", "xlsx": "Excel"}


async def fetch_url(url: str, max_chars: int = MAX_OUT) -> str:
    """Read a public page or document as text for an agent (the same reader as the research manager)."""
    raw = await fetch_raw(url)
    if not raw["ok"]:
        return raw["error"]
    r_url, ctype, body = raw["url"], raw["ctype"], raw["body"]
    s = documents.sniff(body, ctype, r_url)
    if s["kind"] in documents.DOC_KINDS and 200 <= raw["status"] < 300:
        if raw["truncated"]:
            return f"HTTP {raw['status']} — {r_url}\n[مستند غير مقروء: أكبر من الحد ({documents.DOC_MAX_BYTES // 2**20} MB)]"
        d = await documents.parse(body, ctype, r_url)
        if not d.get("ok"):
            return f"HTTP {raw['status']} — {r_url}\n[مستند غير مقروء: {DOC_LABEL.get(s['kind'], s['kind'])} — {d.get('error')}]"
        text = d.get("text") or ""
        tables = documents.tables_to_rows(d.get("tables"))
        bits = [f"نوع: {DOC_LABEL[s['kind']]}"]
        if d.get("pages_total"):
            bits.append(f"صفحات: {d.get('pages_read')}/{d.get('pages_total')}")
        if d.get("ocr_pages"):
            bits.append(f"يحتاج OCR: {len(d['ocr_pages'])} صفحة")
        bits.append(f"اكتمال: {d.get('completeness')}")
        bits += [f"جداول: {len(tables)}", f"بصمة: {content_hash(text + json.dumps(tables, ensure_ascii=False))}"]
        head = [f"HTTP {raw['status']} — {r_url}", PAGE_MARK + " | ".join(bits) + "]"]
        if d.get("completeness") == "needs_ocr" or not (text.strip() or tables):
            head.append("[يحتاج OCR: صفحات ممسوحة ضوئيًا بلا طبقة نص؛ لم يُستخرج منها محتوى، فلا تنسب إليها أرقامًا]")
        if tables:
            head.append(rx.tables_markdown(tables, TABLES_BUDGET))
        return _clip("\n".join(head) + "\n\n" + text, max_chars)
    if "text" in ctype or "json" in ctype or "xml" in ctype:
        txt = body.decode(raw["charset"] or "utf-8", errors="replace")
    else:
        txt = f"[محتوى غير نصي: {ctype}]"
    if "html" not in ctype:
        return _clip(f"HTTP {raw['status']} — {r_url}\n\n{txt}", max_chars)
    text = _html_to_text(txt)
    info = rx.extract(txt)  # what the page states about itself, verbatim: dates, publisher, tables, offers
    head = [f"HTTP {raw['status']} — {r_url}"]
    line = rx.summary_line(info)
    via = ["قُرئت عبر المتصفح (Chromium)"] if raw.get("via") == "browser" else []
    head.append(PAGE_MARK + " | ".join([x for x in (line,) if x] + via + [f"جداول: {len(info['tables'])}", f"بصمة: {content_hash(text)}"]) + "]")
    if info["offers"]:
        head.append("عروض منظمة في الصفحة (Schema.org): " + "؛ ".join(
            f"{o['name']} = {o['price']} {o['currency']}".strip() for o in info["offers"][:8]))
    if info["tables"]:
        head.append(rx.tables_markdown(info["tables"], TABLES_BUDGET))
    return _clip("\n".join(head) + "\n\n" + text, max_chars)


# DuckDuckGo answers a burst of requests from one server with 202 (bot check) and then keeps refusing for
# minutes, and probing during the block extends it (measured 2026-11-25: 10/10 sequential queries spaced 1-2 s
# succeeded; about eight back-to-back ones triggered a block lasting more than 5 minutes). Parallel agents
# produced exactly that burst. So every DuckDuckGo request goes through one gate: spaced, cached, and after a
# refusal it is not called again until the cooldown passes (other providers answer meanwhile).
DDG_INTERVAL = float(os.environ.get("DDG_INTERVAL_S", "2.5"))
DDG_COOLDOWN = float(os.environ.get("DDG_COOLDOWN_S", "600"))
CACHE_TTL = 3600
_ddg_gate = {"lock": None, "next": 0.0, "cool_until": 0.0}
_cache: dict[str, tuple[float, list, str]] = {}
STATS = {"gnews_requests": 0, "ddg_requests": 0, "ddg_blocked": 0, "ddg_skipped_cooldown": 0, "cache_hits": 0}


class _Blocked(Exception):
    pass


async def _ddg_request(send):
    if _ddg_gate["lock"] is None:
        _ddg_gate["lock"] = asyncio.Lock()
    async with _ddg_gate["lock"]:
        now = time.monotonic()
        if now < _ddg_gate["cool_until"]:
            STATS["ddg_skipped_cooldown"] += 1
            raise _Blocked()
        if now < _ddg_gate["next"]:
            await asyncio.sleep(_ddg_gate["next"] - now)
        STATS["ddg_requests"] += 1
        try:
            r = await send()
        finally:
            _ddg_gate["next"] = time.monotonic() + DDG_INTERVAL
        if r.status_code in (202, 403, 429):
            STATS["ddg_blocked"] += 1
            _ddg_gate["cool_until"] = time.monotonic() + DDG_COOLDOWN
            raise _Blocked()
        return r


_ddg_browser_gate = {"lock": None, "next": 0.0, "cool_until": 0.0}


def _ddg_parse_html(text: str) -> list[dict]:
    """Results of html.duckduckgo.com (same markup whether read by httpx or by the browser worker)."""
    links = re.findall(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', text, re.S)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', text, re.S)
    out = []
    for i, (href, title) in enumerate(links[:8]):
        href = html.unescape(href)
        if href.startswith("//"):
            href = "https:" + href
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        if "duckduckgo.com/y.js" in href:  # sponsored result
            continue
        out.append({"title": _html_to_text(title), "url": href,
                    "snippet": _html_to_text(snippets[i]) if i < len(snippets) else ""})
    return out


async def _ddg_browser(query: str) -> list[dict]:
    """DuckDuckGo through the Chromium worker: DuckDuckGo answers plain HTTP from many server IPs with a 202 bot
    check (measured on the AGOS host 2026-12-21: lite and html endpoints both 202, the same page in Chromium 200 with
    results). One page at a time, spaced; a gate the browser meets (captcha) closes this path for the cooldown."""
    _net_gate("_ddg_browser")
    from .research import browser  # noqa: PLC0415
    if not browser.configured():
        return []
    g = _ddg_browser_gate
    if g["lock"] is None:
        g["lock"] = asyncio.Lock()
    async with g["lock"]:
        now = time.monotonic()
        if now < g["cool_until"]:
            return []
        if now < g["next"]:
            await asyncio.sleep(g["next"] - now)
        STATS["ddg_browser"] = STATS.get("ddg_browser", 0) + 1
        try:
            r = await browser.BrowserClient().render(browser.BrowserRequest(
                url="https://html.duckduckgo.com/html/?" + urlencode({"q": query}), wait_s=8))
        finally:
            g["next"] = time.monotonic() + DDG_INTERVAL
    if not r.ok:
        if r.needs_human or r.failure in ("captcha", "blocked"):
            g["cool_until"] = time.monotonic() + DDG_COOLDOWN
        return []
    out = _ddg_parse_html(r.html or "")
    if out:
        STATS["ddg_browser_ok"] = STATS.get("ddg_browser_ok", 0) + 1
    return out


async def _ddg(query: str) -> list[dict]:
    """DuckDuckGo lite over HTTP; when DuckDuckGo refuses this server (bot check, or the gate's cooldown after one),
    the same search runs in the browser worker instead of giving up."""
    _net_gate("_ddg")
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={"User-Agent": UA}) as c:
            r = await _ddg_request(lambda: c.get("https://lite.duckduckgo.com/lite/", params={"q": query}))
    except _Blocked:
        out = await _ddg_browser(query)
        if out:
            return out
        raise
    if r.status_code != 200:
        return []
    links = re.findall(r"<a[^>]+href=\"([^\"]+)\"[^>]*class='result-link'[^>]*>(.*?)</a>", r.text, re.S)
    snippets = re.findall(r"<td class='result-snippet'>(.*?)</td>", r.text, re.S)
    out = []
    for i, (href, title) in enumerate(links[:8]):
        href = html.unescape(href)
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        out.append({"title": _html_to_text(title), "url": href,
                    "snippet": _html_to_text(snippets[i]) if i < len(snippets) else ""})
    return out


async def _ddg_html(query: str) -> list[dict]:
    """Second DuckDuckGo endpoint, behind the same gate."""
    _net_gate("_ddg_html")
    async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await _ddg_request(lambda: c.post("https://html.duckduckgo.com/html/", data={"q": query}))
    if r.status_code != 200:
        return []
    return _ddg_parse_html(r.text)


async def _wikipedia(query: str, lang: str) -> list[dict]:
    _net_gate("_wikipedia")
    url = (f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&format=json"
           f"&srlimit=5&srsearch={quote_plus(query)}")
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA}) as c:
        r = await c.get(url)
    if r.status_code != 200:
        return []
    return [{"title": h["title"], "url": f"https://{lang}.wikipedia.org/wiki/{quote_plus(h['title'].replace(' ', '_'))}",
             "snippet": _html_to_text(h.get("snippet", ""))} for h in r.json().get("query", {}).get("search", [])]


GNEWS_DECODE = 3  # Google News links are encoded; this many are resolved to the publisher's URL


async def _gnews_decode(c: httpx.AsyncClient, link: str) -> str | None:
    """Resolve a news.google.com/rss/articles/<id> link to the publisher's URL (keyless, two requests)."""
    gid = link.split("/articles/", 1)[-1].split("?", 1)[0]
    if not gid:
        return None
    sg = ts = None
    for path in (f"https://news.google.com/rss/articles/{gid}", f"https://news.google.com/articles/{gid}"):
        page = await c.get(path)
        h = page.text
        sg, ts = re.search(r'data-n-a-sg="([^"]+)"', h), re.search(r'data-n-a-ts="([^"]+)"', h)
        if sg and ts:
            break
        STATS["gnews_last_error"] = f"article page {page.status_code} {str(page.url)[:70]} len={len(h)}"
    if not (sg and ts):
        return None
    req = [[["Fbv4je", f'["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                       f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts.group(1)},"{sg.group(1)}"]', None, "generic"]]]
    r = await c.post("https://news.google.com/_/DotsSplashUi/data/batchexecute", data={"f.req": json.dumps(req)},
                     headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    try:
        url = json.loads(json.loads(r.text.split("\n\n", 1)[1])[0][2])[1]
    except Exception:  # noqa: BLE001
        STATS["gnews_last_error"] = f"batchexecute {r.status_code} {r.text[:80]!r}"
        if r.status_code == 429:  # stop decoding for a while instead of hammering
            STATS["gnews_429"] = STATS.get("gnews_429", 0) + 1
            STATS["gnews_cool_until"] = time.monotonic() + 300
        return None
    return url if isinstance(url, str) and url.startswith("http") else None


async def _gnews(query: str) -> list[dict]:
    """Google News RSS (keyless): recent articles, useful for markets, launches and competitors."""
    _net_gate("_gnews")
    ar = bool(re.search(r"[\u0600-\u06FF]", query))
    loc = "hl=ar&gl=SA&ceid=SA:ar" if ar else "hl=en-US&gl=US&ceid=US:en"
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA}, follow_redirects=True,
                                 cookies={"CONSENT": "YES+cb", "SOCS": "CAI"}) as c:  # EU IPs get a consent page otherwise
        r = await c.get(f"https://news.google.com/rss/search?q={quote_plus(query)}&{loc}")
        if r.status_code != 200 or "<item>" not in r.text:
            STATS["gnews_last_error"] = f"rss {r.status_code} {str(r.url)[:60]}"
            return []
        items = re.findall(r"<item>(.*?)</item>", r.text, re.S)[:GNEWS_DECODE]

        def tag(it, name):
            m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", it, re.S)
            return _html_to_text(m.group(1)) if m else ""
        urls: list = []
        for it in items[:GNEWS_DECODE]:  # one at a time: parallel decodes got HTTP 429 from Render's IP
            if STATS.get("gnews_429", 0) and time.monotonic() < STATS.get("gnews_cool_until", 0):
                break
            try:
                urls.append(await _gnews_decode(c, tag(it, "link")))
            except Exception as e:  # noqa: BLE001
                urls.append(e)
            await asyncio.sleep(1.0)
    bad = [u for u in urls if not isinstance(u, str)]
    if bad and len(bad) == len(urls) and isinstance(bad[0], Exception):
        STATS["gnews_last_error"] = f"decode: {type(bad[0]).__name__}"
    out = []
    for i, it in enumerate(items):
        u = urls[i] if i < len(urls) else None
        meta = f"{tag(it, 'source')} — {tag(it, 'pubDate')}".strip(" —")
        if isinstance(u, str):
            out.append({"title": tag(it, "title"), "url": u, "snippet": meta})
        elif tag(it, "link").startswith("https://news.google.com/"):
            # the publisher URL could not be resolved from this server (HTTP 429): the headline and publisher are
            # real and the link opens the article in a browser, but nothing of the article itself was read
            out.append({"title": tag(it, "title"), "url": tag(it, "link"),
                        "snippet": meta + f" — {HEADLINE_ONLY}؛ لم يُقرأ نص المقال، فلا تنسب إليه أرقامًا"})
    return out


_tavily_gate = {"cool_until": 0.0}
TAVILY_COOLDOWN = 600.0


async def _tavily(query: str) -> list[dict]:
    """Tavily search. With TAVILY_API_KEY it uses the owner's (free, 1,000 credits/month) key; without one it uses
    Tavily's documented keyless mode (free, rate-limited, no account: docs.tavily.com/documentation/keyless)."""
    _net_gate("_tavily")
    key = os.environ.get("TAVILY_API_KEY")
    if not key and time.monotonic() < _tavily_gate["cool_until"]:
        STATS["tavily_skipped_cooldown"] = STATS.get("tavily_skipped_cooldown", 0) + 1
        return []
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    STATS["tavily_requests"] = STATS.get("tavily_requests", 0) + 1
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post("https://api.tavily.com/search", json={"query": query, "max_results": 6}, headers=headers)
    if r.status_code != 200:
        STATS["tavily_last_error"] = f"{r.status_code} {r.text[:120]!r}"
        if not key:  # keyless budget spent or refused: leave it alone for a while
            _tavily_gate["cool_until"] = time.monotonic() + TAVILY_COOLDOWN
        return []
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")[:400]}
            for x in r.json().get("results", [])]


async def _brave(query: str) -> list[dict]:
    _net_gate("_brave")
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": 6},
                        headers={"X-Subscription-Token": os.environ["BRAVE_API_KEY"], "Accept": "application/json"})
    if r.status_code != 200:
        return []
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": _html_to_text(x.get("description", ""))}
            for x in r.json().get("web", {}).get("results", [])]


def _register_general():
    """General web providers, looked up at call time so a replaced function (tests, reload) is the one used."""
    registry.register("Tavily", "web", lambda q: _tavily(q), keyless=not os.environ.get("TAVILY_API_KEY"),
                      note="keyless mode is rate-limited per IP (daily cap)")
    registry.register("Brave", "web", lambda q: _brave(q), keyless=False)
    registry.register("DuckDuckGo", "web", lambda q: _ddg(q), reraise=(_Blocked,), note="gated: spaced requests, cooldown after a refusal")
    registry.register("DuckDuckGo HTML", "web", lambda q: _ddg_html(q), reraise=(_Blocked,))
    registry.register("Google News", "news", lambda q: _gnews(q), note="headlines; publisher link decoded when allowed")
    registry.register("Wikipedia", "encyclopedia", lambda q: _wikipedia(q, "ar" if re.search(r"[\u0600-\u06FF]", q) else "en"))
    specialized.register_all()


_register_general()


AUTO_READ = int(os.environ.get("SEARCH_AUTO_READ", "2"))  # pages opened per search, so results are read, not just listed
from .ports import READ_MARK  # noqa: E402,F401  moved to app/ports.py (same object), re-exported
_STOP = set("في من على إلى عن مع the and for of in to a an سعر".split())


def _terms(query: str) -> list[str]:
    return [w for w in re.findall(r"[\w\u064B-\u065F\u0670]{3,}", query.lower()) if w not in _STOP]


def excerpt(text: str, query: str, limit: int = 1400) -> str:
    """The parts of a page worth handing to an agent: lines with figures and the query's words, in page order."""
    terms = _terms(query)
    lines = [ln.strip() for ln in re.split(r"\n+|(?<=[.!؟?])\s+", text) if 25 <= len(ln.strip()) <= 400]
    scored = []
    for i, ln in enumerate(lines):
        low = ln.lower()
        score = sum(1 for t in terms if t in low) * 2 + (2 if re.search(r"\d", ln) else 0)
        if score >= 3:
            scored.append((score, i, ln))
    keep, size = [], 0
    for score, i, ln in sorted(scored, key=lambda x: (-x[0], x[1])):
        if size + len(ln) > limit:
            continue
        keep.append((i, ln))
        size += len(ln)
    return "\n".join(ln for _, ln in sorted(keep))


def _readable(url: str) -> bool:
    return not url.startswith("https://news.google.com/")


async def _auto_read(results: list[dict], query: str) -> list[tuple[str, str]]:
    cands = [x["url"] for x in results if x.get("url", "").startswith("http") and "wikipedia.org" not in x["url"] and _readable(x["url"])][:AUTO_READ + 2]

    async def one(u):
        try:
            return u, await asyncio.wait_for(fetch_url(u, 80000), timeout=20)
        except Exception:  # noqa: BLE001
            return u, ""
    got = await asyncio.gather(*[one(u) for u in cands])
    out = []
    for u, page in got:
        if len(out) >= AUTO_READ or not page.startswith("HTTP 2"):
            continue
        ex = excerpt(page.split("\n", 1)[-1], query)
        if len(ex) >= 40:
            out.append((u, ex))
    return out


VIA = "   — عبر: "


def _result_line(i: int, r: dict, many: bool) -> str:
    line = f"{i}. {r['title']}\n   {r['url']}\n   {r['snippet']}"
    if many and r.get("provider"):
        line += f"\n{VIA}{', '.join([r['provider']] + list(r.get('also_found_by') or []))}"
    return line


HEADLINE_ONLY = "عنوان خبر وناشره فقط"


def found_links(result: str) -> list[dict]:
    """Links a search listed (discovered, not read), with the provider that found each one."""
    m = re.match(r"المصدر: ([^\n]+)", result or "")
    if not m:
        return []
    default = m.group(1).split(" — ")[0].split(" + ")[0].strip()
    body = (result or "").split("\nمقتطفات من صفحات فتحها النظام فعلًا", 1)[0]
    out = []
    for blk in re.split(r"(?m)^(?=\d+\. )", body)[1:]:
        ls = blk.split("\n")
        url = ls[1].strip() if len(ls) > 1 else ""
        if not url.startswith("http"):
            continue
        via = next((x[len(VIA):] for x in ls if x.startswith(VIA)), "")
        provs = [p.strip() for p in via.split(",") if p.strip()] or [default]
        out.append({"url": url[:500], "title": re.sub(r"^\d+\. ", "", ls[0])[:120], "provider": provs[0],
                    "also": provs[1:], "headline_only": HEADLINE_ONLY in blk})
    return out[:20]


def search_meta(result: str) -> dict:
    """What a web_search returned, for the run's research measurements."""
    m = re.match(r"المصدر: ([^\n]+)", result or "")
    return {"provider": m.group(1).strip() if m else None,
            "results": len(re.findall(r"(?m)^\d+\. ", result or "")) if m else 0,
            "read": re.findall(re.escape(READ_MARK) + r"([^\]\s]+)\]", result or ""), "found": found_links(result)}


# report 7 re-audit 2, N-1b: the goal of the run this search belongs to (set by the orchestrator), so a query that is
# only the words of a goal the allowlist does not accept never leaves the server
from .ports import SEARCH_GOAL  # noqa: E402,F401  moved to app/ports.py (same object), re-exported
OUTBOUND_REFUSED = ("لم يُرسل هذا الاستعلام إلى محرك البحث: صياغته مأخوذة من نص الطلب أو تمس إيذاء النفس. "
                    "أعد صياغته موضوعًا محايدًا بكلماتك، أو أجب دون بحث.")


async def search_results(query: str) -> tuple[list, str, str]:
    """The general search chain as data: (results, source label, error). Shared by web_search (agents) and the
    research manager, so both use the same providers, breakers, gates and cache.
    Tavily (keyless, or the owner's free key), Brave if keyed, then DuckDuckGo (gated), Google News, then Wikipedia."""
    query = re.sub(r"\s+", " ", str(query or "")).strip()[:200]
    if not query:
        return [], "", "empty"
    from . import router as _router  # noqa: PLC0415
    if not _router.outbound_query_ok(query, SEARCH_GOAL.get() or None):
        STATS["outbound_refused"] = STATS.get("outbound_refused", 0) + 1
        return [], "", OUTBOUND_REFUSED
    key = query.lower()
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_TTL:
        STATS["cache_hits"] += 1
        return hit[1], hit[2], ""
    results, source = [], ""
    chain = ["Tavily"]  # keyless when no key is set
    if os.environ.get("BRAVE_API_KEY"):
        chain.append("Brave")
    chain += ["DuckDuckGo", "DuckDuckGo HTML"]
    extra = [n for n in specialized.available("web")]  # e.g. a self-hosted SearXNG, asked at the same time
    side = asyncio.ensure_future(registry.fan_out(extra, query)) if extra else None
    for name in chain:
        try:
            results = await registry.call(registry.REGISTRY[name], query, timeout=45)
        except _Blocked:
            results = []
            break  # the gate is closed for both DuckDuckGo endpoints
        except registry.Skipped:
            results = []
        if results:
            source = name.replace(" HTML", "")
            break
    if side:
        got = {n: r for n, r in (await side).items() if r}
        if got:
            results = registry.merge([results] + list(got.values()))
            source = " + ".join([source] * bool(source) + list(got))
    if not results:  # DuckDuckGo refuses many server IPs: news search is keyless and opens real articles
        try:
            gn = registry.REGISTRY["Google News"]
            results = await registry.call(gn, query, timeout=45)
            STATS["gnews_requests"] += 1
            if not results and len(_terms(query)) > 3:  # news search needs most words; long copied text finds nothing
                results = await registry.call(gn, " ".join(_terms(query)[:3]), timeout=45)
        except registry.Skipped:
            results = []
        except Exception as e:  # noqa: BLE001
            STATS["gnews_last_error"] = type(e).__name__
            results = []
        if results:
            source = "Google News"
            STATS["gnews_ok"] = STATS.get("gnews_ok", 0) + 1
    if not results:
        lang = "ar" if re.search(r"[\u0600-\u06FF]", query) else "en"
        try:
            wp = registry.REGISTRY["Wikipedia"]
            results, source = await registry.call(wp, query), f"Wikipedia ({lang})"
            if not results and len(_terms(query)) > 2:  # its search needs every word; retry with the main ones
                results = await registry.call(wp, " ".join(_terms(query)[:2]))
        except registry.Skipped:
            results = []
        except Exception as e:  # noqa: BLE001
            return [], "", f"خطأ في البحث: {e}"
        if results:
            source += " — بحث موسوعي احتياطي؛ النتائج قد لا تجيب عن السؤال"
    if results:
        _cache[key] = (time.monotonic(), results, source)
    return results, source, ""


async def web_search(query: str) -> str:
    """The general search chain, rendered for an agent. The top results are opened and their relevant lines
    appended, marked as read."""
    query = re.sub(r"\s+", " ", str(query or "")).strip()[:200]
    if not query:
        return "خطأ: استعلام فارغ."
    results, source, err = await search_results(query)
    if err:
        return err
    if not results:
        keyed = os.environ.get("TAVILY_API_KEY") or os.environ.get("BRAVE_API_KEY")
        return "لا نتائج." + ("" if keyed else " (محرك البحث المجاني يرفض الطلبات مؤقتًا؛ لا تكرر البحث نفسه. افتح رابطًا معروفًا بـ fetch_url إن كان متاحًا لك، أو استخدم world_bank للبيانات السكانية والاقتصادية.)")
    lines = [f"المصدر: {source}"] + [_result_line(i, r, " + " in source) for i, r in enumerate(results, 1)]
    read = await _auto_read(results, query) if AUTO_READ else []
    if read:
        lines.append("\nمقتطفات من صفحات فتحها النظام فعلًا (استشهد بالرابط عند استخدام رقم منها):")
        lines += [f"{READ_MARK}{u}]\n{ex}" for u, ex in read]
    return _clip("\n".join(lines), 8000)


WB_URL = "https://api.worldbank.org/v2/country/{c}/indicator/{i}?format=json&mrv=3"


async def world_bank(spec: str) -> str:
    """Official World Bank indicator values (keyless, reliable): '<ISO3 country> <indicator code>'."""
    _net_gate("world_bank")
    parts = re.findall(r"[A-Za-z0-9._]+", str(spec or ""))
    if len(parts) < 2 or not re.fullmatch(r"[A-Za-z]{2,3}", parts[0]):
        return "خطأ: المدخل «رمز الدولة ورمز المؤشر»، مثل: SAU SP.POP.TOTL"
    country, ind = parts[0].upper(), parts[1].upper()
    url = WB_URL.format(c=country, i=ind)
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA}) as c:
            r = await c.get(url)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        return f"خطأ في الجلب: {type(e).__name__}"
    rows = data[1] if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list) else []
    vals = [x for x in rows if x.get("value") is not None]
    if not vals:
        return f"لا بيانات للمؤشر {ind} في {country}."
    name = vals[0]["indicator"]["value"]
    page = f"https://data.worldbank.org/indicator/{ind}?locations={vals[0]['country']['id']}"
    body = "\n".join(f"- {x['date']}: {x['value']:,}" for x in vals)
    return f"{READ_MARK}{page}]\nالبنك الدولي — {name} ({vals[0]['country']['value']}):\n{body}\nالمصدر: {page}"


def _limits():  # runs in the child before exec
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 2**20, 512 * 2**20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 2**20, 10 * 2**20))
    resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
    os.setsid()


def _reaper_limits():  # the local run_python reaper: RLIMIT_NPROC counts every process of the uid, so the reaper
    # still needs its one fork; the job itself gets NPROC in app/local_seccomp.py right before exec.
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 2**20, 512 * 2**20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 2**20, 10 * 2**20))
    os.setsid()


SANDBOX_TRANSPORT = None  # tests: sandbox.mock_sandbox(...)


async def _sandbox(path: str, payload: dict) -> dict:
    from . import exec_guard, sandbox
    if not exec_guard.active():  # ALLOW_CODE_EXEC unset: exactly the previous path
        return await sandbox.call(path, payload, transport=SANDBOX_TRANSPORT)
    try:  # identity, quotas, concurrency, host-load breaker and per-run limits (app/exec_guard.py)
        if path != "/exec":
            return await sandbox.call(path, exec_guard.files_payload(payload), transport=SANDBOX_TRANSPORT)
        async with exec_guard.slot(payload, kind=payload.get("language", "python")) as t:
            t["result"] = await sandbox.call(path, t["payload"], transport=SANDBOX_TRANSPORT)
        return t["result"]
    except exec_guard.Denied as e:
        return e.as_result()


def sandbox_on() -> bool:
    from . import sandbox
    return sandbox.configured() or SANDBOX_TRANSPORT is not None


def local_exec_enabled() -> bool:
    """The in-process fallback (a child of the agos process, same uid) runs only when the owner opts in with
    AGOS_LOCAL_EXEC=1 (audit C-6/H-5): it shares the app's uid and files, so code there can read and write what agos
    can (the vault directory, tool_policy.json). Even then: no network (seccomp), a new session killed as a whole,
    and agos is non-dumpable (app/main.py) so /proc/<agos>/environ is not readable. It is a development convenience, not isolation."""
    if os.environ.get("AGOS_LOCAL_EXEC") != "1":
        return False
    from .bootstrap import production  # noqa: PLC0415
    # report 7, M-1: described as development only but honoured in production too. Refused there, always.
    return not production()


def _runner_on() -> bool:
    from . import private_runner
    return private_runner.configured()


def python_available() -> bool:
    return sandbox_on() or _runner_on() or local_exec_enabled()


NO_ISOLATION = ("خطأ: لا توجد بيئة تنفيذ معزولة على هذا الخادم (sandbox أو العداء الخاص)، والتنفيذ المحلي معطل "
                "افتراضيًا (AGOS_LOCAL_EXEC=1 لتفعيله في التطوير).")


async def run_python(code: str) -> str:
    """Execute Python: in the sandbox (sandbox_worker/: no network, no secrets, own uid per run) when configured,
    else on the private runner (app/private_runner.py), else locally only with AGOS_LOCAL_EXEC=1, else refused."""
    if not code:
        return "خطأ: لا يوجد كود."
    if sandbox_on():
        from . import sandbox
        return _clip(sandbox.format_exec(await _sandbox("/exec", {"language": "python", "code": code, "timeout_s": 60})))
    if _runner_on():
        from . import private_runner
        try:
            r = await private_runner.run_python(code, timeout_s=60)
        except private_runner.RunnerError as e:
            return f"خطأ في العداء الخاص: {e}"
        if r.get("timed_out"):
            return "خطأ: تجاوز الحد الزمني (60 ثانية)."
        res = f"exit={r.get('exit')}\n--- stdout ---\n{r.get('stdout', '')}"
        if r.get("stderr"):
            res += f"\n--- stderr ---\n{r['stderr']}"
        return _clip(res)
    if not local_exec_enabled():
        return NO_ISOLATION
    from . import exec_guard
    if exec_guard.active():  # in-process fallback: owner identities only, still under the caps and breaker
        from . import sandbox
        try:
            async with exec_guard.slot({"language": "python", "code": code}, local=True) as t:
                t["result"] = {"elapsed_s": None}
                return await _run_local(code)
        except exec_guard.Denied as e:
            return sandbox.format_exec(e.as_result())
    return await _run_local(code)


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _run_local(code: str) -> str:
    me = os.getpid()  # agos is non-dumpable already (app/main.py: PR_SET_DUMPABLE 0)

    from . import local_seccomp
    reaper = local_seccomp.__file__  # a subreaper runs the job: nothing it spawns outlives it (audit H-5)

    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "main.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", reaper, str(me), "20", path, cwd=d,
                env={"PATH": "/usr/bin:/bin", "HOME": d},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, preexec_fn=_reaper_limits)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=25)
            except asyncio.TimeoutError:
                _kill_group(proc.pid)  # the whole group, not only the parent (audit H-5)
                proc.kill()
                await proc.wait()
                return "خطأ: تجاوز الحد الزمني (20 ثانية)."
            finally:
                _kill_group(proc.pid)  # descendants left in the group do not outlive the job
        except Exception as e:  # noqa: BLE001
            return f"خطأ في التشغيل: {e}"
    if proc.returncode == 124 and err.rstrip().endswith(b"reaper: timeout"):
        return "خطأ: تجاوز الحد الزمني (20 ثانية)."
    res = f"exit={proc.returncode}\n--- stdout ---\n{out.decode(errors='replace')}"
    if err:
        res += f"\n--- stderr ---\n{err.decode(errors='replace')}"
    return _clip(res)


async def run_shell(script: str) -> str:
    """bash in the run's sandbox workspace (no network). Offered to agents only when the sandbox is configured."""
    if not script:
        return "خطأ: لا يوجد أمر."
    if not sandbox_on():
        return "خطأ: بيئة التنفيذ غير مفعلة على هذا الخادم."
    from . import sandbox
    return _clip(sandbox.format_exec(await _sandbox("/exec", {"language": "bash", "code": script, "timeout_s": 60})))


async def write_file(spec: str) -> str:
    """{"path": "...", "content": "..."} into the run's sandbox workspace."""
    try:
        d = json.loads(spec) if isinstance(spec, str) else spec
        path, content = str(d["path"]), str(d.get("content") or "")
    except (ValueError, KeyError, TypeError):
        return 'خطأ: المدخل يجب أن يكون {"path": "...", "content": "..."}.'
    if not sandbox_on():
        return "خطأ: بيئة التنفيذ غير مفعلة على هذا الخادم."
    r = await _sandbox("/files/write", {"path": path, "content": content})
    return f"كُتب {r.get('path')} ({r.get('size')} B)." if r.get("ok") else f"خطأ: {r.get('failure')}"


async def read_file(path: str) -> str:
    if not sandbox_on():
        return "خطأ: بيئة التنفيذ غير مفعلة على هذا الخادم."
    r = await _sandbox("/files/read", {"path": path})
    if not r.get("ok"):
        return f"خطأ: {r.get('failure')}"
    return _clip(r.get("content", "") + ("\n...[قُطع الملف]" if r.get("truncated") else ""))


async def request_email(spec) -> str:
    """Files an outgoing email in AGOS Requests for the owner's approval; never sends anything itself."""
    from . import approvals
    return await approvals.request_email(spec)


async def read_with_session(spec) -> str:
    from . import browser_sessions
    return await browser_sessions.read_with_session(spec)


from .ports import EXEC_TOOLS  # noqa: E402,F401  moved to app/ports.py (same object), re-exported
from . import jellykit  # noqa: E402  (pure-compute tools)
SANDBOX_ONLY = ("run_shell", "write_file", "read_file")


def exec_allowed(tool: str, can_exec: bool) -> bool:
    if tool == "request_email":  # only where the owner's approvals center exists
        from . import approvals
        return approvals.enabled()
    if tool == "read_with_session":  # only where the owner has an active authorized browser session
        from . import approvals, browser_sessions
        return approvals.enabled() and bool(browser_sessions.status().get("active"))
    if tool == "browser_handoff":  # only with the browser worker and an https public address for the owner's link
        import os as _os
        from . import browser_sessions
        return browser_sessions.enabled() and (_os.environ.get("AGOS_PUBLIC_URL") or "").startswith("https://")
    if tool == "account_register":  # only where the owner recorded at least one service that allows it
        from . import accounts, approvals
        return approvals.enabled() and any(p.get("automation_allowed")
                                           for p in accounts.signup_policy()["services"].values())
    if tool == "toolsmith":  # only where an isolation exists (never on the host)
        from . import approvals, toolsmith
        return approvals.enabled() and bool(toolsmith.isolation())
    if tool not in EXEC_TOOLS:
        return True
    if tool == "run_python" and not python_available():
        return False  # no isolation and no opt-in: not offered at all
    return can_exec and (tool not in SANDBOX_ONLY or sandbox_on())


_CALC_FUNCS = {"round": round, "min": min, "max": max, "abs": abs, "sum": lambda *a: sum(a[0] if len(a) == 1 else a)}
_CALC_OPS = {"Add": lambda a, b: a + b, "Sub": lambda a, b: a - b, "Mult": lambda a, b: a * b,
             "Div": lambda a, b: a / b, "FloorDiv": lambda a, b: a // b, "Mod": lambda a, b: a % b}
CALC_MAX_LINES = 60
CALC_MAX_BITS = 4096  # about 1233 decimal digits: far past any real figure, and fast (audit H-4: a*a repeated froze
#                       the event loop for every user)


def _bits(x) -> int:
    return abs(x).bit_length() if isinstance(x, int) and not isinstance(x, bool) else 0


CALC_MAX_ITEMS = 1000


def _num(x):
    """Arithmetic only on numbers: a list or tuple (or anything else) is refused, so no sequence repetition."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise ValueError("العمليات الحسابية على الأرقام فقط (القوائم تُمرَّر إلى sum/min/max)")
    return x


def _too_big(x):
    if isinstance(x, complex):  # report 9, M-3: (-8)**(1/3) returned a complex number from a numbers-only calculator
        raise ValueError("النتيجة ليست عددًا حقيقيًا (أس كسري لعدد سالب): اكتب -(8**(1/3)) للجذر الحقيقي")
    if _bits(x) > CALC_MAX_BITS:
        raise ValueError("عدد كبير جدًا")
    if isinstance(x, float) and (x != x or x in (float("inf"), float("-inf"))):  # 1e308*1e308 printed «inf»
        raise ValueError("النتيجة خارج نطاق الأعداد العشرية")
    return x


def _calc_eval(node, env: dict):
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ValueError(f"اسم غير معرّف: {node.id}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        v = _num(_calc_eval(node.operand, env))
        return -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BinOp):
        a, b = _calc_eval(node.left, env), _calc_eval(node.right, env)
        if isinstance(node.op, ast.Pow):
            _num(a), _num(b)
            if abs(b) > 100 or abs(a) > 1e12:
                raise ValueError("أس كبير جدًا")
            if isinstance(b, int) and b > 0 and _bits(a) * b > CALC_MAX_BITS:
                raise ValueError("عدد كبير جدًا")
            return _no_underflow(_too_big(a ** b), a)
        op = _CALC_OPS.get(type(node.op).__name__)
        if not op:
            raise ValueError("عملية غير مسموحة")
        _num(a), _num(b)  # audit H-4 round 2: (1,)*10**8 and [0]*10**9 multiplied a sequence, not a number
        if isinstance(node.op, ast.Mult) and _bits(a) + _bits(b) > CALC_MAX_BITS + 1:
            raise ValueError("عدد كبير جدًا")
        r = _too_big(op(a, b))
        if isinstance(node.op, (ast.Mult, ast.Div)):
            return _no_underflow(r, a, b)
        return r
    if isinstance(node, (ast.List, ast.Tuple)):  # a flat list of numbers, only to hand to sum/min/max/round
        if len(node.elts) > CALC_MAX_ITEMS:
            raise ValueError("قائمة طويلة جدًا")
        return [_num(_calc_eval(e, env)) for e in node.elts]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CALC_FUNCS and not node.keywords:
        args = [_calc_eval(a, env) for a in node.args]
        if node.func.id == "round" and (len(args) > 2 or any(isinstance(x, list) for x in args)
                                        or (len(args) == 2 and (not isinstance(args[1], int) or abs(args[1]) > 15))):
            raise ValueError("round(عدد، منازل من -15 إلى 15)")
        return _too_big(_CALC_FUNCS[node.func.id](*args))
    raise ValueError("تعبير غير مسموح (أرقام وعمليات حسابية وround/min/max/abs/sum فقط)")


def _calc_show(v) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_calc_show(x) for x in v) + "]"
    if isinstance(v, float):
        if v == 0:
            return "0.0"
        # report 10, R-5: 15 significant digits hid digits that matter (10**15+0.3 showed «1e+15»,
        # 12345678901234.56 showed «...234.6»). Fifteen digits are shown only where they lose nothing but binary
        # noise (0.1+0.2 -> 0.3: within 4 ulps of the value); otherwise the shortest form that reads back exactly.
        t = format(v, ",.15g")
        if not (abs(v) < 1e13 and abs(float(t.replace(",", "")) - v) <= 4 * math.ulp(v)):
            t = format(v, ",")
        return t if any(c in t for c in ".en") else t + ".0"
    return f"{v:,}"


def _no_underflow(r, a, b=None):
    """Report 10, R-5: 1e-300*1e-300 printed 0.0 while an overflow was refused: a non-zero result that vanished
    below the float range is refused too, with its own message."""
    if isinstance(r, float) and a != 0 and (b is None or b != 0) and abs(r) < sys.float_info.min:
        raise ValueError("النتيجة أصغر من نطاق الأعداد العشرية (اقتراب من الصفر يفقد الدقة)")
    return r


def calculate_lines(program: str) -> dict:
    """The calculation as data: {ok, lines: [{expr, value} | {expr, error}], skipped?}. ok is True only when every line
    produced a value (audit 22, M-1: a failed line used to be text after the expression, so callers that read the
    output's prefix reported ok for 1/0). calculate() renders this; nothing else decides ok."""
    import ast
    raw = [ln.strip() for ln in str(program or "").replace(";", "\n").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    lines: list[str] = []
    for ln in raw:  # a bracket left open continues on the next line (agents write multi-line lists and dicts)
        if lines and sum(lines[-1].count(o) - lines[-1].count(c) for o, c in ("()", "[]", "{}")) > 0:
            lines[-1] += " " + ln
        else:
            lines.append(ln)
    if not lines:
        return {"ok": False, "lines": [], "error": "لا توجد عمليات."}
    env, out = {}, []
    for ln in lines[:CALC_MAX_LINES]:
        try:
            name, expr = (None, ln)
            m = re.match(r"^([A-Za-z_\u0600-\u06FF][\w\u0600-\u06FF]*)\s*=(?!=)\s*(.+)$", ln)
            if m:
                name, expr = m.group(1), m.group(2)
            if len(expr) > 400:
                raise ValueError("تعبير طويل جدًا")
            v = _calc_eval(ast.parse(re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", expr.replace("×", "*").replace("÷", "/")), mode="eval").body, env)
            # report 9, H-2: every float used to be rounded to 6 places *and stored*, so 0.00000045 * 1,000,000 gave 0.
            # The full value is kept for the next lines; only the display may be shortened (_calc_show).
            if name:
                env[name] = v
            out.append({"expr": name or expr, "value": _calc_show(v)})
        except ZeroDivisionError:
            out.append({"expr": ln, "error": "قسمة على صفر"})
        except (ValueError, SyntaxError, TypeError, OverflowError) as e:
            out.append({"expr": ln, "error": str(e)})
    res: dict = {"ok": all("value" in x for x in out), "lines": out}
    if len(lines) > CALC_MAX_LINES:
        res["skipped"] = len(lines) - CALC_MAX_LINES
    return res


async def calculate(program: str) -> str:
    """Exact arithmetic without running code: lines of `name = expression` or bare expressions.
    Safe on any server (no code execution), so the free provider can calculate too.
    The text is rendered from calculate_lines(): a program with a failed line starts with the error mark on its own
    line, so every reader of the prefix (toolbox.run, tool_contract.classify, gates.post_tool) agrees with its ok."""
    from . import tool_contract  # noqa: PLC0415
    res = calculate_lines(program)
    if not res["lines"]:
        return f"{tool_contract.ERROR_MARK}: {res['error']}"
    out = [f"{x['expr']} = {x['value']}" if "value" in x else f"{x['expr']} → {tool_contract.ERROR_MARK}: {x['error']}"
           for x in res["lines"]]
    if res.get("skipped"):
        out.append(f"...تُجوهلت {res['skipped']} سطرًا")
    if not res["ok"]:
        bad = sum("error" in x for x in res["lines"])
        out.insert(0, f"{tool_contract.ERROR_MARK}: فشل {bad} من {len(res['lines'])} سطر في الحساب؛ "
                      "لا تبنِ على سطر فاشل.")
    return _clip("\n".join(out))


async def research_sources(spec: str) -> str:
    """Specialized sources asked at the same time: academic (Crossref, arXiv, OpenAlex if keyed) or code (GitHub).
    Input: '<kind>: <query>', e.g. 'academic: coffee consumption Saudi Arabia'. Lists results; it does not read them."""
    kind, _, q = str(spec or "").partition(":")
    kind, q = kind.strip().lower(), re.sub(r"\s+", " ", q).strip()[:200]
    if kind not in specialized.KINDS or not q:
        return "خطأ: المدخل «النوع: الاستعلام»، والأنواع: academic أو code. مثال: academic: coffee market Saudi Arabia"
    names = specialized.available(kind)
    if not names:
        return f"لا مصادر مفعّلة للنوع {kind}."
    got = await registry.fan_out(names, q)
    ok = [n for n, r in got.items() if r]
    if not ok:
        why = "؛ ".join(f"{n}: {'مُعطّل مؤقتًا بعد أخطاء متتالية' if r is None else 'لا نتائج أو خطأ'}" for n, r in got.items())
        return f"لا نتائج. ({why})"
    results = registry.merge([got[n] for n in ok])[:10]
    lines = [f"المصدر: {' + '.join(ok)}"] + [_result_line(i, r, True) for i, r in enumerate(results, 1)]
    lines.append("\nهذه قوائم من فهارس متخصصة (عناوين وملخصات)، لا نصوص قُرئت؛ افتح الرابط بـ fetch_url قبل الاستشهاد برقم منه.")
    return _clip("\n".join(lines), 6000)


async def ask_owner(spec) -> str:
    """A question to the owner mid-run (Telegram). Sensitive values go to the vault; the agent gets only their name."""
    from . import approvals, telegram
    d = spec if isinstance(spec, dict) else {"question": str(spec or "")}
    q = " ".join(str(d.get("question") or "").split())[:600]
    if len(q) < 5:
        return "اكتب السؤال كاملًا في question."
    name = str(d.get("secret_name") or "").strip().upper() or None
    if name and (not telegram.SECRET_NAME.match(name) or name in telegram.PROTECTED):
        return "secret_name يجب أن يكون بالأحرف الإنجليزية الكبيرة، مثل SUPPLIER_PORTAL_PASSWORD."
    return await telegram.ask(approvals.RUN_ID.get(), q, name)


async def _browser_handoff(spec) -> str:
    from . import browser_sessions
    return await browser_sessions.browser_handoff(spec)


async def _account_register(spec) -> str:
    from . import accounts
    return await accounts.account_register(spec)


async def _owner_mail_self_test(spec) -> str:
    """Builtin behind the owner's mail test (only app/admin.py mail_test reaches it, through the registry and the
    effects ledger). Returns the receipt as JSON text, or an error text (nothing confirmed)."""
    from . import admin
    return await admin.mail_self_test(spec if isinstance(spec, dict) else {})


async def _approved_mail_send(spec) -> str:
    """Builtin behind an approved mail.send (only app/admin.py _execute_mail_request reaches it, through the registry,
    the contract and the effects ledger). Returns the receipt as JSON text, or an error text (nothing was sent)."""
    from . import admin
    return await admin.approved_mail_send(spec if isinstance(spec, dict) else {})


async def _monitor_alert_mail(spec) -> str:
    """Builtin behind a monitor alert mail (only app/admin.py send_monitor_alert reaches it, through the registry, the
    contract and the effects ledger). Self-addressed; returns the receipt as JSON text, or an error text."""
    from . import admin
    return await admin.monitor_alert_mail(spec if isinstance(spec, dict) else {})


async def _approved_request(kind: str, spec) -> str:
    """Builtins behind the approved AGOS Requests of app/admin.py _gateway_run (only it reaches them, through the
    registry, the contract and the effects ledger). Returns the receipt as JSON text, or an error text."""
    from . import admin
    return await admin.approved_request_effect(kind, spec if isinstance(spec, dict) else {})


async def _approved_session_read(spec) -> str:
    return await _approved_request("browser.session_read", spec)


async def _approved_account_register(spec) -> str:
    return await _approved_request("account.register", spec)


async def _approved_tool_promote(spec) -> str:
    return await _approved_request("tool.promote", spec)


async def _approved_whatsapp_send(spec) -> str:
    return await _approved_request("whatsapp.send", spec)


async def _registration_verify_read(spec) -> str:
    """Builtin behind the verification read of an owner-reported registration (only app/admin.py
    run_registration_verify reaches it, through the registry and the contract). Returns the receipt (JSON) or an
    error text (nothing was read)."""
    from . import accounts
    return await accounts.registration_verify_effect(spec if isinstance(spec, dict) else {})


async def _owner_browser_input(spec) -> str:
    """Builtin behind the owner's clicks / keys in a live login or hand-off context (app/admin.py run_owner_effect).
    The events themselves are staged in memory, never an input: see browser_sessions.input_effect."""
    from . import browser_sessions
    return await browser_sessions.input_effect(spec if isinstance(spec, dict) else {})


async def _owner_browser_fill(spec) -> str:
    """Builtin behind «type the saved value» (account identifier / secret, generated signup password, mail code):
    the value is read inside browser_sessions.fill_effect and never leaves it."""
    from . import browser_sessions
    return await browser_sessions.fill_effect(spec if isinstance(spec, dict) else {})


async def _telegram_owner_send(spec) -> str:
    """Builtin behind every Telegram message: the delivery of one durable outbox row to the owner's chat."""
    from . import telegram
    return await telegram.send_effect(spec if isinstance(spec, dict) else {})


async def _telegram_owner_chat(spec) -> str:
    """Builtin behind an action in the owner's chat (delete his message holding a secret, acknowledge his button)."""
    from . import telegram
    return await telegram.chat_effect(spec if isinstance(spec, dict) else {})


async def _telegram_bot_admin(spec) -> str:
    """Builtin behind the bot's own configuration from the owner's settings (getMe, webhook, commands)."""
    from . import telegram
    return await telegram.bot_admin_effect(spec if isinstance(spec, dict) else {})


async def _google_account_admin(spec) -> str:
    """Builtin behind the owner's Google account connect (code exchange) and disconnect (revoke at Google)."""
    from . import admin
    return await admin.google_account_effect(spec if isinstance(spec, dict) else {})


async def _owner_mailbox_read(spec) -> str:
    """Builtin behind every read of the connected mailbox for the owner (inbox, sent lookup, OTP candidates)."""
    from . import admin
    return await admin.mailbox_effect(spec if isinstance(spec, dict) else {})


async def _credential_probe_read(spec) -> str:
    """Builtin behind the check of one stored account secret at the service's official endpoint."""
    from . import accounts
    return await accounts.probe_effect(spec if isinstance(spec, dict) else {})


async def _mcp_server_admin(spec) -> str:
    """Builtin behind contacting a configured MCP server for the owner (initialize + tools/list)."""
    from . import mcp_client
    return await mcp_client.admin_effect(spec if isinstance(spec, dict) else {})


async def _owner_browser_login(spec) -> str:
    """Builtin behind the owner opening a login context in the browser worker."""
    from . import browser_sessions
    return await browser_sessions.login_effect(spec if isinstance(spec, dict) else {})


async def _toolsmith(spec) -> str:
    from . import toolsmith
    return await toolsmith.toolsmith(spec)


TOOLS = {
    "ask_owner": {"fn": ask_owner, "arg": "spec",
                  "desc": "سؤال المالك أثناء العمل عبر Telegram وانتظار رده (حتى 20 دقيقة، و3 أسئلة كحد أقصى للمهمة). استخدمه فقط لمعلومة لا تُعرف إلا منه وتغيّر النتيجة. لكلمة مرور أو رمز تحقق أضف secret_name: تُحفظ القيمة في الخزنة ولا تصلك. المدخل: {\"spec\": {\"question\": \"...\"}} أو {\"spec\": {\"question\": \"...\", \"secret_name\": \"OTP_CODE\"}}"},
    "web_search": {"fn": web_search, "arg": "query", "desc": "بحث في الويب. المدخل: {\"query\": \"...\"}"},
    "world_bank": {"fn": world_bank, "arg": "query",
                   "desc": "بيانات رسمية من البنك الدولي (سكان، دخل، تضخم...). المدخل: {\"query\": \"SAU SP.POP.TOTL\"}. رموز مفيدة: SP.POP.TOTL السكان، SP.URB.TOTL سكان المدن، NY.GDP.PCAP.CD نصيب الفرد من الناتج بالدولار، FP.CPI.TOTL.ZG التضخم، SP.POP.1564.TO السكان 15-64"},
    "research_sources": {"fn": research_sources, "arg": "query",
                         "desc": "بحث في مصادر متخصصة معًا: أوراق علمية (Crossref وarXiv) أو مستودعات برمجيات (GitHub). المدخل: {\"query\": \"academic: coffee consumption Saudi Arabia\"} أو {\"query\": \"code: web crawler\"}"},
    "fetch_url": {"fn": fetch_url, "arg": "url", "desc": "قراءة صفحة ويب كنص. المدخل: {\"url\": \"https://...\"}"},
    "calculate": {"fn": calculate, "arg": "program",
                  "desc": "حاسبة دقيقة (ليست كودًا): أسطر بصيغة name = expression أو تعبيرات، بأرقام و+ - * / // % ** وround/min/max/abs/sum. مثال: {\"program\": \"units = 5000\\nprice = 9.5\\nrevenue = units * price\"}"},
    "run_python": {"fn": run_python, "arg": "code",
                   "desc": "تشغيل كود Python 3 معزول (لا شبكة مضمونة، 20 ثانية). اطبع النتائج بـprint. المدخل: {\"code\": \"...\"}"},
    "run_shell": {"fn": run_shell, "arg": "script",
                  "desc": "تشغيل أوامر bash في مساحة عمل المهمة المعزولة (بلا شبكة، 60 ثانية؛ متاح python3 وnumpy وpandas وmatplotlib وjq وsqlite3). الملفات تبقى بين الخطوات. المدخل: {\"script\": \"ls -la && python3 x.py\"}"},
    "write_file": {"fn": write_file, "arg": "spec",
                   "desc": "كتابة ملف نصي في مساحة عمل المهمة. المدخل: {\"spec\": {\"path\": \"data/a.csv\", \"content\": \"...\"}}"},
    "read_file": {"fn": read_file, "arg": "path", "desc": "قراءة ملف نصي من مساحة عمل المهمة. المدخل: {\"path\": \"data/a.csv\"}"},
    "request_email": {"fn": request_email, "arg": "spec",
                      "desc": "اقتراح رسالة بريد على المالك. لا تُرسل شيئًا: تُسجَّل في «طلبات AGOS» ولا تُرسل إلا بعد موافقته. استخدمها فقط إذا طلب المستخدم صراحةً إرسال بريد. المدخل: {\"spec\": {\"to\": \"name@example.com\", \"subject\": \"...\", \"body\": \"...\"}}"},
    "read_with_session": {"fn": read_with_session, "arg": "url",
                          "desc": "قراءة صفحة تحتاج تسجيل دخول، بجلسة متصفح صرّح بها المالك لهذا النطاق. قراءة فقط، وكل قراءة تحتاج موافقة المالك في «طلبات AGOS»؛ بعد موافقته استدعِها مرة أخرى بالرابط نفسه لتحصل على النص. المدخل: {\"url\": \"https://...\"}"},
    "browser_handoff": {"fn": _browser_handoff, "arg": "spec",
                        "desc": "حين تحتاج صفحة إلى تسجيل دخول أو رمز تحقق أو تحقق بخطوتين أو CAPTCHA أو موافقة يدوية: تفتح الصفحة في جلسة متصفح معزولة للمهمة ويُرسل للمالك رابط قصير الأجل ليكمل الخطوة بنفسه، ثم تُستأنف المهمة بالجلسة نفسها. لا تحاول حل CAPTCHA أو تخمين رمز. المدخل: {\"spec\": {\"url\": \"https://...\", \"reason\": \"login|otp|mfa|captcha|approval\", \"purpose\": \"...\"}}"},
    "account_register": {"fn": _account_register, "arg": "spec",
                         "desc": "طلب تسجيل حساب جديد في خدمة، فقط إن أذن المالك بها في سياسة التسجيل وبهوية سمح بها. يُسجَّل طلب في «طلبات AGOS» ولا يُنشأ شيء قبل موافقته، ثم يكمل المالك النموذج والشروط وأي تحقق بنفسه. المدخل: {\"spec\": {\"service\": \"example.com\", \"identifier\": \"owner@example.com\", \"purpose\": \"...\"}}"},
    "owner_mail_self_test": {"fn": _owner_mail_self_test, "arg": "spec",
                             "desc": "اختبار بريد المالك: رسالة واحدة من حساب Google المربوط إلى الحساب نفسه. للمالك وحده من لوحة المالك؛ لا تُعرض على الوكلاء."},
    "approved_mail_send": {"fn": _approved_mail_send, "arg": "spec",
                           "desc": "إرسال بريد وافق عليه المالك في «طلبات AGOS»، عبر سجل الآثار. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "monitor_alert_mail": {"fn": _monitor_alert_mail, "arg": "spec",
                           "desc": "تنبيه المراقبة بالبريد إلى حساب المالك نفسه، عبر سجل الآثار. داخلي؛ لا يُعرض على الوكلاء."},
    "approved_session_read": {"fn": _approved_session_read, "arg": "spec",
                              "desc": "قراءة بجلسة متصفح وافق عليها المالك في «طلبات AGOS»، عبر العقد وسجل الآثار. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "approved_account_register": {"fn": _approved_account_register, "arg": "spec",
                                  "desc": "تنفيذ تسجيل حساب وافق عليه المالك في «طلبات AGOS»، عبر العقد وسجل الآثار. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "approved_tool_promote": {"fn": _approved_tool_promote, "arg": "spec",
                              "desc": "ترقية أداة مولّدة وافق عليها المالك في «طلبات AGOS»، عبر العقد وسجل الآثار. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "approved_whatsapp_send": {"fn": _approved_whatsapp_send, "arg": "spec",
                               "desc": "إرسال رسالة واتساب وافق عليها المالك في «طلبات AGOS»، عبر العقد وسجل الآثار. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "registration_verify_read": {"fn": _registration_verify_read, "arg": "spec",
                                 "desc": "قراءة تحقق واحدة لتسجيل حساب أبلغ المالك بإكماله، بجلسة التسجيل نفسها وعبر العقد. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "owner_browser_input": {"fn": _owner_browser_input, "arg": "spec",
                            "desc": "نقل نقرات المالك ومفاتيحه إلى نافذة تسجيل دخول أو تسليم حيّة، عبر العقد وسياسة الأمان. القيم المكتوبة لا تدخل السجلات. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "owner_browser_fill": {"fn": _owner_browser_fill, "arg": "spec",
                           "desc": "كتابة قيمة محفوظة (معرّف أو سر حساب، كلمة مرور تسجيل، رمز بريد) في نافذة تسجيل دخول أو تسليم حيّة، عبر العقد وسياسة الأمان. القيمة لا تُعاد ولا تُسجَّل. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "telegram_owner_send": {"fn": _telegram_owner_send, "arg": "spec",
                            "desc": "تسليم رسالة واحدة من صندوق Telegram الدائم إلى محادثة المالك فقط (سياسة المستلم في العقد). للمالك وحده؛ لا تُعرض على الوكلاء."},
    "telegram_owner_chat": {"fn": _telegram_owner_chat, "arg": "spec",
                            "desc": "إجراء في محادثة المالك على Telegram (حذف رسالته التي تحمل سرًا، تأكيد زرّه). للمالك وحده؛ لا تُعرض على الوكلاء."},
    "telegram_bot_admin": {"fn": _telegram_bot_admin, "arg": "spec",
                           "desc": "إعداد بوت Telegram من إعدادات المالك (التحقق من الرمز، Webhook، الأوامر). للمالك وحده؛ لا تُعرض على الوكلاء."},
    "google_account_admin": {"fn": _google_account_admin, "arg": "spec",
                             "desc": "ربط حساب Google للمالك (تبادل رمز التفويض) أو فصله (إلغاء التفويض لدى Google)، عبر العقد وسياسة الأمان. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "owner_mailbox_read": {"fn": _owner_mailbox_read, "arg": "spec",
                           "desc": "قراءة صندوق بريد المالك المربوط (الوارد، التحقق من رسالة مرسلة، رموز التحقق) عبر العقد وسياسة الأمان. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "credential_probe_read": {"fn": _credential_probe_read, "arg": "spec",
                              "desc": "فحص سر حساب محفوظ لدى الخدمة الرسمية الخاصة به، عبر العقد وسياسة الأمان. القيمة لا تُعاد ولا تُسجَّل. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "mcp_server_admin": {"fn": _mcp_server_admin, "arg": "spec",
                         "desc": "الاتصال بخادم MCP أضافه المالك لقراءة أدواته (initialize وtools/list)، عبر العقد وسياسة الأمان. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "owner_browser_login": {"fn": _owner_browser_login, "arg": "spec",
                            "desc": "فتح نافذة تسجيل دخول للمالك في متصفح العزل لصفحة يحددها، عبر العقد وسياسة الأمان. للمالك وحده؛ لا تُعرض على الوكلاء."},
    "toolsmith": {"fn": _toolsmith, "arg": "spec",
                  "desc": "إنشاء أداة Python مساعدة صغيرة (حساب فقط: بلا شبكة ولا ملفات) مع اختباراتها. تُفحص وتُختبر في بيئة معزولة، ثم يُطلب من المالك اعتمادها؛ لا تُستخدم قبل موافقته. المصدر يجب أن يعرّف def run(args) والاختبارات دوال test_* تستورد tool. المدخل: {\"spec\": {\"name\": \"vat_calc\", \"description\": \"...\", \"source\": \"def run(args): ...\", \"tests\": \"import tool\\ndef test_a(): assert tool.run({...}) == ...\"}}"},
}


async def _jellykit_dispatch(name: str, args) -> str:
    """Run one jellykit pure-compute tool. Only the registry calls this, inside its gateway."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != name:
        return f"{tool_contract.ERROR_MARK}: تنفيذ مباشر للأداة '{name}' خارج سجل الأدوات مرفوض؛ لم يُنفَّذ شيء."
    fn = jellykit.call(name)
    if fn is None:
        return f"{tool_contract.ERROR_MARK}: أداة غير مسجلة: {name}"
    try:
        # off the event loop (audit H-4): a slow pure-compute call must not stall every other request
        return str(await asyncio.to_thread(fn, args if isinstance(args, dict) else {}))
    except Exception as e:
        return f"{tool_contract.ERROR_MARK}: فشل تنفيذ {name}: {e}"

# ------------------------------------------------------------------ jellykit (pure-compute calculators)
# Each jellykit tool routes through the same gateway: registry tier/roles, contract schema/limits/usage log.
_jellykit_tools = {
    "add": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("add")},
    "add_days": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("add_days")},
    "area_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("area_converter")},
    "average_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("average_calculator")},
    "bmi_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("bmi_calculator")},
    "break_even_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("break_even_calculator")},
    "bytes_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("bytes_converter")},
    "cagr_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("cagr_calculator")},
    "compound_interest": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("compound_interest")},
    "date_difference": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("date_difference")},
    "dice_roller": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("dice_roller")},
    "discount_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("discount_calculator")},
    "divide": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("divide")},
    "duration_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("duration_calculator")},
    "electricity_cost_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("electricity_cost_calculator")},
    "exponent_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("exponent_calculator")},
    "factorial_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("factorial_calculator")},
    "fibonacci": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("fibonacci")},
    "fraction_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("fraction_calculator")},
    "fuel_cost_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("fuel_cost_calculator")},
    "gcd_lcm": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("gcd_lcm")},
    "golden_ratio": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("golden_ratio")},
    "length_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("length_converter")},
    "logarithm_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("logarithm_calculator")},
    "markup_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("markup_calculator")},
    "modulo_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("modulo_calculator")},
    "multiply": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("multiply")},
    "number_base_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("number_base_converter")},
    "percentage_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("percentage_calculator")},
    "percentage_change": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("percentage_change")},
    "prime_checker": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("prime_checker")},
    "profit_margin": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("profit_margin")},
    "proportion_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("proportion_calculator")},
    "quadratic_solver": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("quadratic_solver")},
    "random_name": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("random_name")},
    "random_number": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("random_number")},
    "random_picker": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("random_picker")},
    "ratio_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("ratio_calculator")},
    "roi_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("roi_calculator")},
    "roman_numerals": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("roman_numerals")},
    "rule_of_72": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("rule_of_72")},
    "salary_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("salary_calculator")},
    "simple_interest": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("simple_interest")},
    "speed_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("speed_converter")},
    "split_bill": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("split_bill")},
    "subtract": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("subtract")},
    "temperature_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("temperature_converter")},
    "time_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("time_calculator")},
    "timestamp_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("timestamp_converter")},
    "tip_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("tip_calculator")},
    "unit_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("unit_converter")},
    "unit_price": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("unit_price")},
    "unix_timestamp": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("unix_timestamp")},
    "vat_calculator": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("vat_calculator")},
    "volume_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("volume_converter")},
    "week_number": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("week_number")},
    "weight_converter": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("weight_converter")},
    "weighted_average": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("weighted_average")},
    "working_days": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("working_days")},
}
# ------------------------------------------------------------------ jellykit batch-3 tools (pure-compute)
# Same gateway as the calculators: registry tier/roles, contract schema/limits/usage log.
_batch3_tools = {
    'amount_in_words': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('amount_in_words')},
    'ascii_converter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('ascii_converter')},
    'aspect_ratio_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('aspect_ratio_calculator')},
    'character_counter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('character_counter')},
    'cidr_splitter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('cidr_splitter')},
    'code_point_converter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('code_point_converter')},
    'commission_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('commission_calculator')},
    'conventional_commit': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('conventional_commit')},
    'conversion_rate_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('conversion_rate_calculator')},
    'cpc_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('cpc_calculator')},
    'cpm_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('cpm_calculator')},
    'csv_delimiter_converter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('csv_delimiter_converter')},
    'csv_formatter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('csv_formatter')},
    'csv_split_column': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('csv_split_column')},
    'csv_to_json': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('csv_to_json')},
    'csv_to_tsv': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('csv_to_tsv')},
    'ctr_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('ctr_calculator')},
    'dpi_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('dpi_calculator')},
    'duplicate_word_finder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('duplicate_word_finder')},
    'emi_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('emi_calculator')},
    'extract_hashtags': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('extract_hashtags')},
    'extract_mentions': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('extract_mentions')},
    'extract_numbers': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('extract_numbers')},
    'extract_phone_numbers': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('extract_phone_numbers')},
    'fancy_text_generator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('fancy_text_generator')},
    'fancy_to_plain_text': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('fancy_to_plain_text')},
    'find_replace': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('find_replace')},
    'freelance_rate_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('freelance_rate_calculator')},
    'git_branch_name': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('git_branch_name')},
    'github_url_parser': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('github_url_parser')},
    'grid_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('grid_calculator')},
    'hashtag_formatter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('hashtag_formatter')},
    'html_decode': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('html_decode')},
    'html_entities': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('html_entities')},
    'http_headers_reference': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('http_headers_reference')},
    'http_status': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('http_status')},
    'inflation_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('inflation_calculator')},
    'ip_range_to_cidr': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('ip_range_to_cidr')},
    'json_diff': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_diff')},
    'json_escape': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_escape')},
    'json_flatten': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_flatten')},
    'json_formatter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_formatter')},
    'json_minifier': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_minifier')},
    'json_path': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_path')},
    'json_sort_keys': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_sort_keys')},
    'json_to_csv': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_to_csv')},
    'json_to_tsv': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_to_tsv')},
    'json_to_yaml': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_to_yaml')},
    'json_unescape': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_unescape')},
    'json_unflatten': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_unflatten')},
    'json_validator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('json_validator')},
    'jwt_decoder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('jwt_decoder')},
    'jwt_generator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('jwt_generator')},
    'jwt_inspect': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('jwt_inspect')},
    'line_counter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('line_counter')},
    'line_numbers': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('line_numbers')},
    'loan_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('loan_calculator')},
    'lorem_ipsum': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('lorem_ipsum')},
    'markdown_toc': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('markdown_toc')},
    'mime_lookup': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('mime_lookup')},
    'mortgage_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('mortgage_calculator')},
    'number_to_words': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('number_to_words')},
    'paragraph_counter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('paragraph_counter')},
    'percentile_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('percentile_calculator')},
    'px_to_rem': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('px_to_rem')},
    'query_string_builder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('query_string_builder')},
    'query_string_parser': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('query_string_parser')},
    'reading_time': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('reading_time')},
    'regex_escape': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('regex_escape')},
    'remove_duplicate_lines': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('remove_duplicate_lines')},
    'remove_empty_lines': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('remove_empty_lines')},
    'remove_extra_spaces': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('remove_extra_spaces')},
    'repeated_phrase_finder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('repeated_phrase_finder')},
    'responsive_font_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('responsive_font_calculator')},
    'revenue_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('revenue_calculator')},
    'reverse_lines': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('reverse_lines')},
    'roas_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('roas_calculator')},
    'savings_goal': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('savings_goal')},
    'semver_compare': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('semver_compare')},
    'sentence_counter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sentence_counter')},
    'shuffle_lines': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('shuffle_lines')},
    'small_caps_text': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('small_caps_text')},
    'smart_quotes': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('smart_quotes')},
    'sort_lines': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sort_lines')},
    'spacing_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('spacing_calculator')},
    'sql_formatter': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sql_formatter')},
    'sql_in_clause': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sql_in_clause')},
    'sql_insert_generator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sql_insert_generator')},
    'sql_minifier': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('sql_minifier')},
    'standard_deviation': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('standard_deviation')},
    'statistics_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('statistics_calculator')},
    'strip_html_tags': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('strip_html_tags')},
    'text_analyzer': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('text_analyzer')},
    'text_cleaner': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('text_cleaner')},
    'text_diff': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('text_diff')},
    'text_redactor': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('text_redactor')},
    'trim_whitespace': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('trim_whitespace')},
    'tsv_to_csv': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('tsv_to_csv')},
    'unicode_inspector': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('unicode_inspector')},
    'upside_down_text': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('upside_down_text')},
    'url_cleaner': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('url_cleaner')},
    'url_decoder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('url_decoder')},
    'url_encoder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('url_encoder')},
    'url_parser': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('url_parser')},
    'utm_builder': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('utm_builder')},
    'utm_cleaner': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('utm_cleaner')},
    'viewport_calculator': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('viewport_calculator')},
    'whitespace_visualizer': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('whitespace_visualizer')},
    'yaml_to_json': {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc('yaml_to_json')},
}
TOOLS.update(_batch3_tools)

# ------------------------------------------------------------------ jellykit text & data utilities (pure-compute)
# Same gateway as the calculators: registry tier/roles, contract schema/limits/usage log.
_textutils_tools = {
    "slugify": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("slugify")},
    "word_count": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("word_count")},
    "reverse_string": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("reverse_string")},
    "palindrome_check": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("palindrome_check")},
    "anagram_check": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("anagram_check")},
    "base64_encode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("base64_encode")},
    "base64_decode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("base64_decode")},
    "hex_encode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("hex_encode")},
    "hex_decode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("hex_decode")},
    "url_encode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("url_encode")},
    "url_decode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("url_decode")},
    "json_validate": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("json_validate")},
    "json_pretty": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("json_pretty")},
    "csv_to_table": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("csv_to_table")},
    "md5_hash": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("md5_hash")},
    "sha1_hash": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("sha1_hash")},
    "sha256_hash": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("sha256_hash")},
    "uuid_generate": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("uuid_generate")},
    "luhn_check": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("luhn_check")},
    "isbn_check": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("isbn_check")},
    "password_strength": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("password_strength")},
    "case_convert": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("case_convert")},
    "truncate_text": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("truncate_text")},
    "extract_urls": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("extract_urls")},
    "extract_emails": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("extract_emails")},
    "levenshtein": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("levenshtein")},
    "rot13": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("rot13")},
    "caesar_cipher": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("caesar_cipher")},
    "morse_encode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("morse_encode")},
    "morse_decode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("morse_decode")},
    "binary_encode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("binary_encode")},
    "binary_decode": {"fn": _jellykit_dispatch, "arg": "spec", "desc": jellykit.desc("binary_decode")},
}
TOOLS.update(_textutils_tools)
TOOLS.update(_jellykit_tools)






async def call_tool(name: str, args: dict, allowed: set[str]) -> str:
    """Every agent tool call: the tool registry checks the name, the role and the tier (auto / owner approval /
    forbidden) before anything runs (app/tool_registry.py)."""
    from . import tool_registry
    return await tool_registry.call(name, args, allowed)


# F3 (#579): agent-facing egress (search providers, page reads, World Bank) runs only inside one of the four read
# builtins the registry admitted (tool_registry.call / call_data open GATEWAY with that name). Each network leaf asserts
# it itself (tests/test_outbound_inventory.py), so no other module can reach a provider around the registry.
from .ports import NET_TOOLS  # noqa: E402,F401  moved to app/ports.py (same object), re-exported


def _net_gate(fn: str) -> None:
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() not in NET_TOOLS:
        raise NotThroughGateway(fn)


from .ports import NotThroughGateway  # noqa: E402,F401  moved to app/ports.py (same class), re-exported


def _gate(name: str) -> None:
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != name:
        raise NotThroughGateway(name)


async def call_builtin(name: str, args) -> str:
    """Runs a builtin tool with no permission check; only the tool registry calls this, and only inside its gateway
    (the role, tier and contract checks ran first). Called any other way it refuses and runs nothing."""
    from . import tool_contract  # noqa: PLC0415
    if tool_contract.GATEWAY.get() != name:
        return (f"{tool_contract.ERROR_MARK}: تنفيذ مباشر للأداة '{name}' خارج سجل الأدوات مرفوض؛ "
                "لم يُنفَّذ شيء.")
    spec = TOOLS[name]
    val = args.get(spec["arg"]) if isinstance(args, dict) else args
    if val is None and isinstance(args, dict) and len(args) == 1:
        val = next(iter(args.values()))
    if val is None and isinstance(args, dict) and name == "world_bank":
        val = " ".join(str(args.get(k) or "") for k in ("country", "indicator"))
    if name == "ask_owner":
        return await ask_owner(args if isinstance(args, dict) and "question" in args else (val or {}))
    if name == "request_email":
        return await request_email(args if isinstance(args, dict) and "to" in args else (val or {}))
    if name in ("browser_handoff", "account_register", "toolsmith", "owner_mail_self_test", "approved_mail_send",
                "monitor_alert_mail", "approved_session_read", "approved_account_register", "approved_tool_promote",
                "approved_whatsapp_send", "registration_verify_read", "owner_browser_input", "owner_browser_fill",
                "telegram_owner_send", "telegram_owner_chat", "telegram_bot_admin", "google_account_admin",
                "owner_mailbox_read", "credential_probe_read", "mcp_server_admin", "owner_browser_login"):
        return await spec["fn"](args if isinstance(args, dict) and "spec" not in args else (val or {}))
    if name == "write_file":
        if isinstance(args, dict) and "path" in args:
            val = args
        return await spec["fn"](val if isinstance(val, dict) else str(val or ""))
    if name in jellykit.JK_TOOLS:
        # pure local computation: registry+contract checks already ran (gateway), the function needs the arg object
        fn = jellykit.call(name)
        if fn is None:
            return f"{tool_contract.ERROR_MARK}: أداة غير مسجلة: {name}"
        arg = args if isinstance(args, dict) else (val or {})
        try:
            return str(await asyncio.to_thread(fn, arg if isinstance(arg, dict) else {}))
        except Exception as e:  # the function already returns error text for known bad input; this is the last resort
            return f"{tool_contract.ERROR_MARK}: فشل تنفيذ {name}: {e}"
    return await spec["fn"](str(val or ""))


# ------------------------------------------------------------------ structured results, through the gateway
# The research manager needs the data behind four registered read tools, not their rendered text. These are those
# same tools (same providers, reader, breakers and cache), run by tool_registry.call_data inside the gateway: the
# registry's role and tier checks and the tool contract (schema, per-run limit, timeout, retry, output verification,
# usage log) apply to every call. Each returns (data, text); the text is what the contract verifies and logs.
async def _data_web_search(q: str, mode: str):
    _gate("web_search")
    res, src, err = await search_results(q)
    data = {"results": res, "source": src, "error": err}
    if err:
        return data, (err if err.startswith("خطأ") else f"خطأ: {err}")
    if not res:
        keyed = os.environ.get("TAVILY_API_KEY") or os.environ.get("BRAVE_API_KEY")
        return data, "لا نتائج." + ("" if keyed else " (محرك البحث المجاني يرفض الطلبات مؤقتًا؛ لا تكرر البحث نفسه. افتح رابطًا معروفًا بـ fetch_url إن كان متاحًا لك، أو استخدم world_bank للبيانات السكانية والاقتصادية.)")
    return data, _clip("\n".join([f"المصدر: {src}"] + [_result_line(i, r, " + " in src) for i, r in enumerate(res, 1)]))


async def _data_research_sources(spec: str, mode: str):
    _gate("research_sources")
    kind, _, q = str(spec or "").partition(":")
    kind, q = kind.strip().lower(), re.sub(r"\s+", " ", q).strip()[:200]
    if mode == "open_access":  # legal open copies of one DOI (Unpaywall), for an academic result
        urls = await specialized.open_access(q) if kind == "academic" and q else []
        return urls, ("\n".join(urls) if urls else "لا نسخ مفتوحة معروفة.")
    if kind not in specialized.KINDS or not q:
        return None, "خطأ: المدخل «النوع: الاستعلام»، والأنواع: academic أو code."
    names = specialized.available(kind)
    got = await registry.fan_out(names, q) if names else {}
    data = {"names": names, "got": got}
    ok = [n for n, r in got.items() if r]
    if not ok:
        return data, "لا نتائج."
    merged = registry.merge([got[n] for n in ok])[:10]
    return data, _clip("\n".join([f"المصدر: {' + '.join(ok)}"] + [_result_line(i, r, True) for i, r in enumerate(merged, 1)]), 6000)


async def _data_world_bank(spec: str, mode: str):
    _gate("world_bank")
    txt = await world_bank(spec)
    return txt, txt


async def _data_fetch_url(url: str, mode: str):
    _gate("fetch_url")
    url = str(url or "").strip()
    if mode == "raw":  # robots.txt and other policy reads: the raw response, no page parsing
        raw = await fetch_raw(url, timeout=8.0)
        if not raw.get("ok"):
            return raw, f"خطأ: تعذّرت قراءة {url} ({raw.get('error') or raw.get('failure') or 'network_error'})"
        return raw, f"HTTP {raw.get('status')} — {raw.get('url') or url} ({len(raw.get('body') or b'')} bytes)"
    rd = await read_url(url)
    if rd.get("failure"):
        return rd, f"خطأ: تعذّرت قراءة {url} ({rd['failure']})"
    return rd, f"HTTP {rd.get('status') or 200} — {rd.get('url') or url}\n{(rd.get('text') or '')[:MAX_OUT]}"


DATA = {"web_search": _data_web_search, "research_sources": _data_research_sources,
        "world_bank": _data_world_bank, "fetch_url": _data_fetch_url}


# ---- the orchestrator reaches this module only through ports.builtin_tools() ------------------------------------
# Exactly the names of ports.BUILTIN_TOOLS_ATTRS, each read from this module at call time (a monkeypatched attribute
# of this module is what the orchestrator sees). Nothing else of this module is reachable through it.
class _BuiltinTools:
    __slots__ = ()
    TOOLS = property(lambda self: TOOLS)
    DATA = property(lambda self: DATA)
    BROWSER_STATS = property(lambda self: BROWSER_STATS)
    call_builtin = property(lambda self: call_builtin)
    local_exec_enabled = property(lambda self: local_exec_enabled)
    exec_allowed = property(lambda self: exec_allowed)
    fetch_meta = property(lambda self: fetch_meta)
    search_meta = property(lambda self: search_meta)
    _resolve_public = property(lambda self: _resolve_public)
    _result_line = property(lambda self: _result_line)
    _clip = property(lambda self: _clip)
    excerpt = property(lambda self: excerpt)
    _calc_eval = property(lambda self: _calc_eval)


def _install_builtin_tools() -> None:
    from . import ports  # noqa: PLC0415
    ports.install_builtin_tools(_BuiltinTools())


_install_builtin_tools()
