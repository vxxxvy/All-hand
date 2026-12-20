"""Final Report Builder: the final report is assembled from saved, already-reviewed results, section by section.

Why (production run 84cca6feac24): the final answer was one long model call (up to 5 continuation parts) plus a
full rewrite on rejection, ~16 calls, written from scratch after every agent had finished. When the quota ran out in
that step, nothing of the report existed and every result was unusable.

Now:
- the skeleton is fixed by the plan: one section per root task, filled with that task's reviewed output as is
  (deterministic: no call), with its sources and, if it did not pass review, a visible banner and the reasons;
- the model writes only what needs wording across sections: the executive summary and recommendations (one call);
- the limits, data-needed and sources sections are built by code from the run's own records;
- each section is saved with a fingerprint of its inputs, so a resumed or follow-up run reuses an unchanged
  section and rebuilds the report from saved sections; a section that fails does not lose the others.
"""
from __future__ import annotations

import hashlib
import json
import re
import time

URL = re.compile(r"https?://[^\s)\]>»\"']+")


def fp(*parts) -> str:
    """Stable fingerprint of a section's inputs."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:20]


def urls(text: str) -> list[str]:
    return list(dict.fromkeys(u.rstrip(".,،؛:") for u in URL.findall(text or "")))


_QUOTED = re.compile(r"«([^»]{3,200})»|\"([^\"]{3,200})\"")
_FIGURE = re.compile(r"\d[\d,.\u066b\u066c]*\d|\d")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")


def issue_needles(issues: list[str], title: str = "") -> list[str]:
    """What a reviewer's issues point at in a section: quoted passages and figures of two or more digits."""
    out: list[str] = []
    for i in issues or []:
        i = str(i).translate(_DIGITS)
        for a, b in _QUOTED.findall(i):
            q = (a or b).strip()
            if q and q != title.strip() and q not in out:
                out.append(q)
        for f in _FIGURE.findall(i):
            if len(re.sub(r"\D", "", f)) >= 2 and f not in out:
                out.append(f)
    return out


def mentions_any(text: str, needles: list[str]) -> bool:
    t = (text or "").translate(_DIGITS)
    return any(n in t for n in needles)


def lost_sources(before: str, after: str, read: set[str] | None) -> list[str]:
    """Sources the old text cited that the new one dropped: every one when `read` is None, else the read ones."""
    have = {u.rstrip("/") for u in urls(after)}
    return [u for u in urls(before) if u.rstrip("/") not in have
            and (read is None or u in read or u.rstrip("/") in read)]


def _issues(t: dict) -> list[str]:
    if t.get("status") != "failed":
        return []
    att = t.get("attempts") or []
    k = att[t["best_attempt"] - 1] if t.get("best_attempt") and t["best_attempt"] <= len(att) else (att or [{}])[-1]
    return [str(i) for i in ((k.get("verdict") or {}).get("issues") or [])][:3]


def task_sections(tasks: list[dict]) -> list[dict]:
    """One section per root task, in plan order, from its reviewed output. No model call."""
    out = []
    for t in tasks:
        if not t.get("output") or t.get("status") not in ("done", "failed"):
            continue
        status = "verified" if t["status"] == "done" else "unverified"
        text = str(t["output"]).strip()
        out.append({"id": f"task:{t['id']}", "kind": "task", "task": t["id"], "title": t.get("title") or t["id"],
                    "status": status, "issues": _issues(t), "text": text, "sources": urls(text),
                    "fp": fp("task", t["id"], status, text), "by": "code", "at": time.time()})
    return out


def digest(text: str, limit: int) -> str:
    """What the summary writer needs from a section: its headings and the lines that carry figures or sources,
    in order, within `limit` characters (the full text stays in the report)."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    keep = [ln for ln in lines if ln.startswith("#") or re.search(r"\d", ln) or "http" in ln or ln.startswith(("- **", "**"))]
    out, n = [], 0
    for ln in keep or lines:
        if n + len(ln) + 1 > limit:
            break
        out.append(ln)
        n += len(ln) + 1
    return "\n".join(out)


def limits_section(tasks: list[dict], gaps: list[str], checks_note: str) -> dict:
    lines = []
    for t in tasks:
        if t.get("status") == "failed":
            why = "؛ ".join(_issues(t))
            lines.append(f"- القسم «{t.get('title')}» لم يجتز المراجعة" + (f": {why}" if why else "") + ". استخدمه بحذر.")
        elif t.get("status") in ("skipped", "pending", "running"):
            lines.append(f"- المهمة «{t.get('title')}» لم تُنفذ؛ لا يغطي التقرير هذا الجزء.")
    for g in gaps:
        lines.append(f"- {g}")
    if checks_note:
        lines.append(f"- {checks_note.strip().splitlines()[0][:400]}")
    text = "\n".join(lines) if lines else "- لا نواقص مسجلة: كل الأقسام اجتازت المراجعة ولم يوثق البحث نقصًا."
    need = [g for g in gaps]
    if need:
        text += "\n\n### بيانات مطلوبة لقرار موثوق\n" + "\n".join(f"- {g}" for g in need)
    return {"id": "limits", "kind": "limits", "title": "حدود هذا التقرير ونواقصه", "status": "verified", "text": text,
            "sources": [], "fp": fp("limits", text), "by": "code", "at": time.time()}


def sources_section(sections: list[dict], read: set[str]) -> dict:
    """Every link cited, the sections that cite it, and whether the system really read it."""
    where: dict[str, list[str]] = {}
    for s in sections:
        for u in s.get("sources") or []:
            where.setdefault(u, []).append(s["title"])
    rows = []
    for i, (u, secs) in enumerate(where.items(), 1):
        mark = "قرأه النظام" if u in read or u.rstrip("/") in read else "لم يقرأه النظام"
        rows.append(f"{i}. {u} — {mark} — يستند إليه: {'، '.join(dict.fromkeys(secs))}")
    text = "\n".join(rows) if rows else "لم يُستشهد بأي رابط في الأقسام."
    return {"id": "sources", "kind": "sources", "title": "المصادر وربطها بالأقسام", "status": "verified", "text": text,
            "sources": list(where), "fp": fp("sources", text), "by": "code", "at": time.time()}


_HEAD = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def _nest(title: str, text: str) -> tuple[str, str]:
    """A task output that opens with its own heading supplies the section title (no doubled «## task / ## heading»
    pair), and its inner headings are nested under the section (never above ###), outside code fences."""
    lines = (text or "").strip().splitlines()
    if lines and _HEAD.match(lines[0].strip()):
        title = _HEAD.match(lines[0].strip()).group(2).strip("# ").strip() or title
        lines = lines[1:]
    out, fence = [], False
    for ln in lines:
        if ln.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else _HEAD.match(ln)
        out.append("#" * min(6, max(3, len(m.group(1)) + 1)) + " " + m.group(2) if m else ln)
    return title, "\n".join(out).strip()


def assemble(sections: list[dict]) -> str:
    """The report, rebuilt from saved sections only. The summary (if any) leads; task sections follow in plan order."""
    out = []
    for s in sections:
        if s["kind"] == "summary":
            out.append(s["text"].strip())
            continue
        title, body = _nest(s["title"], s["text"]) if s["kind"] == "task" else (s["title"], s["text"].strip())
        head = f"## {title}"
        if s["kind"] == "task" and s["status"] != "verified":
            reasons = "؛ ".join(s.get("issues") or [])
            body = (f"> تنبيه: هذا القسم لم يجتز المراجعة" + (f" ({reasons})" if reasons else "")
                    + "، فلا تعامل أرقامه كحقائق.\n\n" + body)
        out.append(f"{head}\n\n{body}")
    return link_figures("\n\n".join(x for x in out if x).strip())


_EREF = re.compile(r"\[(E\d{1,3})\]\((https?://[^\s)]+)\)")
_ANYURL = re.compile(r"https?://[^\s)\]]+")
_UNIT = re.compile(r"ريال|دولار|%|٪|مليون|مليار|ألف|SAR|USD")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")


def _figs(line: str) -> set[str]:
    body = re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", _ANYURL.sub("", line))
    return {n for n in re.findall(r"(?<![\w.])\d+(?:[.,]\d+)?", body) if not _YEAR.fullmatch(n)}


def link_figures(text: str) -> str:
    """Deterministic provenance, no model call: a line that restates figures already cited elsewhere in the report
    (a table row or bullet carrying [E#](url)) gets those evidence links appended — only when every figure in the
    line is found in cited lines, so nothing new is ever attributed. A source line whose label year contradicts the
    year in its own URL path (e.g. «2024: …/2022/10/…») is flagged instead of silently trusted."""
    lines = text.splitlines()
    eurl: dict[str, str] = {}
    src: dict[str, set[str]] = {}
    for ln in lines:
        refs = _EREF.findall(ln)
        for e, u in refs:
            eurl.setdefault(e, u)
        for n in _figs(_EREF.sub("", ln)) if refs else ():
            src.setdefault(n, set()).update(e for e, _ in refs)
    out, fence = [], False
    for ln in lines:
        if ln.lstrip().startswith("```"):
            fence = not fence
        st = ln.lstrip()
        urls_in = _ANYURL.findall(ln)
        if not fence and len(urls_in) == 1 and not st.startswith("|"):
            m = re.search(r"/((?:19|20)\d\d)/", urls_in[0])
            label = [y for y in _YEAR.findall(_ANYURL.sub("", ln))]
            if m and label and m.group(1) not in label and "تاريخ الرابط" not in ln:
                ln = ln.rstrip() + f" (تنبيه: الرابط مؤرخ {m.group(1)}، لا {label[0]})"
        if fence or not st or st.startswith(("#", "|", ">")) or urls_in or not _UNIT.search(ln):
            out.append(ln)
            continue
        figs = _figs(ln)
        if figs and all(f in src for f in figs):
            ids = sorted(set().union(*(src[f] for f in figs)), key=lambda x: int(x[1:]))[:3]
            ln = ln.rstrip() + " (" + "، ".join(f"[{e}]({eurl[e]})" for e in ids) + ")"
        out.append(ln)
    return "\n".join(out)


def locate(issues: list[str], verdict: dict, sections: list[dict]) -> list[str]:
    """Which sections a rejection is about: arithmetic/plausibility findings carry the figures they flag, the
    reviewer's notes may name a section. Anything not located is about the summary (which ties sections together)."""
    hits: list[str] = []
    ids = {s["id"] for s in sections if s["kind"] == "task"} | {"summary"}
    hits += [x for x in verdict.get("failed_sections") or [] if x in ids]  # the parts a sectioned review failed
    probes = [str(e.get("stated")) for e in verdict.get("arithmetic") or [] if e.get("stated") is not None]
    for i in verdict.get("plausibility") or []:
        if i.get("severity") == "error":
            probes += [str(x) for x in i.get("values") or []]
    for s in sections:
        if s["kind"] != "task":
            continue
        plain = re.sub(r"[,\u066c]", "", s["text"])
        if any(p and p.replace(".0", "") in plain for p in probes):
            hits.append(s["id"])
        elif any(s["title"] and s["title"] in i for i in issues):
            hits.append(s["id"])
    return list(dict.fromkeys(hits)) or ["summary"]


def file_record(name: str, content: str, fmt: str = "text/markdown") -> dict:
    data = content.encode("utf-8")
    return {"name": name, "format": fmt, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "created_at": time.time()}


def verify_file(rec: dict, content: str | None, must_contain: list[str]) -> bool:
    """A delivered file exists only if its content is stored, matches its checksum, decodes, and holds the report."""
    if not content or not rec:
        return False
    data = content.encode("utf-8")
    if len(data) != rec.get("bytes") or hashlib.sha256(data).hexdigest() != rec.get("sha256"):
        return False
    return all(m and m.strip()[:80] in content for m in must_contain)


# Told to the final reviewer: these parts are written by code from the run's own records, so they are not claims to
# disprove (production run 800730a01259: the reviewer called «كل الأقسام اجتازت المراجعة» an unsupported claim).
SYSTEM_NOTE = ("قسما «حدود الدراسة» و«المصادر وربطها بالأقسام» يكتبهما النظام آليًا من سجل التشغيل (نتائج المراجعة ونواقص البحث "
               "والصفحات المقروءة)، فليسا ادعاءات للنموذج اللغوي؛ لا ترفض الجواب بسببهما.")
