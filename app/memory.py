"""Long-term memory for the orchestrator.

Each browser owns a private memory space (a random secret; the server only stores its SHA-256).
After a run, the orchestrator distils durable items (who the user is, their projects, decisions,
researched findings, a one-line task summary). Before the next run it recalls the relevant ones
(lexical BM25 tuned for Arabic + importance + recency, plus the latest task summaries for
follow-ups) and gives them to the planner. Items can supersede older ones; the user can list,
delete or clear everything.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter

import os

import httpx

from . import egress

from . import memory_hybrid as hybrid
from . import store as sb
from .llm import LLM, LLMError

KINDS = ("profile", "project", "decision", "finding", "task")

# Nature = where an item came from and how far it can be trusted. Kind says *what* it is about;
# nature says *who asserted it*. Only user_stated / user_confirmed may be attributed to the user.
NATURES = ("user_stated", "user_confirmed", "external_source", "task_output", "inferred", "assumption", "scenario",
           "unverified")
TRUST = {"user_confirmed": 5, "user_stated": 4, "external_source": 3, "task_output": 2, "inferred": 1, "assumption": 1,
         "unverified": 1, "scenario": 0}
# Shown to the user and the planner. Derived from the nature (not from the model) so it cannot be inflated.
CONFIDENCE = {"user_confirmed": 0.95, "user_stated": 0.9, "external_source": 0.7, "task_output": 0.5, "inferred": 0.4,
              "assumption": 0.3, "unverified": 0.2, "scenario": 0.0}
# Natures the user may set from the memory panel (user_stated needs a quote, external_source needs a URL).
USER_SETTABLE = ("user_confirmed", "assumption", "scenario")
USER_NATURES = ("user_stated", "user_confirmed")
NATURE_LABEL = {"user_stated": "صرّح به المستخدم", "user_confirmed": "أكده المستخدم", "external_source": "من مصدر خارجي",
                "task_output": "نتيجة أو توصية من الفريق", "inferred": "استنتاج غير مصرّح به",
                "assumption": "افتراض/تقدير", "scenario": "سيناريو اختباري/افتراضي", "unverified": "مصدر غير مؤكد"}
# Cues that a request is a test, example or hypothetical. False positives only make memory more cautious.
_HYPO = re.compile(r"(افترض|لنفترض|نفترض|بافتراض|افتراضي|سيناريو|تخيل|تخيّل|وهمي|وهمية|مثال تجريبي|بيانات اختبار|"
                   r"للاختبار|لغرض الاختبار|اختبار الذاكرة|اختبر الذاكرة|مشروع تجريبي|\bhypothetical\b|\bsuppose\b|"
                   r"\bimagine\b|\bdummy\b|\btest data\b|\bscenario\b)", re.I)
_ESTIMATE = re.compile(r"(تقدير|تقديري|تقريب|تقريبًا|تقريبا|متوقع|[أايتن]?توقع|يُتوقع|ربما|حوالي|نحو \d|قد يصل|افتراض|\bestimate)", re.I)
_URL = re.compile(r"https?://[^\s)\]}>\"'،]+")
_NUM = re.compile(r"\d[\d,٬.]*")
TABLE = os.environ.get("MEMORY_TABLE", "memories")  # override only for staging tests
MAX_ITEMS = 500
RECALL_LIMIT = 10
RECENT_TASKS = 2
# a request that continues earlier work (production 650454fbeaf4: «وكيل ذكاء اصطناعي مفتوح المصدر» got two unrelated
# recent tasks about connectors as «team notes»; recent tasks are for «كمّل»، «طوّرها», not for every new request)
_FOLLOW = re.compile(r"(?:^|\s)(?:كم[ّ]?ل|أكمل|اكمل|تابع|واصل|طو[ّ]?ر|عد[ّ]?ل|حد[ّ]?ث|أعد|اعد|نفس|السابق|السابقة|"
                     r"الماضي|الماضية|المهمة\s+الأخيرة|آخر\s+مهمة|continue|again|previous|last\s+(?:task|run)|follow[- ]?up)",
                     re.I)
CONTEXT_BUDGET = 3500  # characters handed to the planner

_SECRET = re.compile(r"(sk-[A-Za-z0-9_\-]{10,}|sbp_[A-Za-z0-9]{10,}|eyJ[A-Za-z0-9_\-]{20,}|"
                     r"\b(?=[A-Za-z]*\d)[A-Za-z0-9]{32,}\b|password|كلمة المرور|كلمة السر)", re.I)


def space_hash(space: str) -> str:
    return hashlib.sha256(space.encode()).hexdigest()


def valid_space(space: str | None) -> bool:
    return bool(space) and 20 <= len(space) <= 200 and re.fullmatch(r"[A-Za-z0-9_\-]+", space) is not None


# ---------------- text scoring (Arabic-aware) ----------------
_DIAC = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_STOP = set("في من على الى إلى عن مع هذا هذه ذلك التي الذي ما ماذا كيف هل او أو و ثم لا لم لن ان أن إن كان كانت "
            "يكون اريد أريد ابغى عندي لدي بين كل بعد قبل حتى عند the a an of to in on for and or is are with".split())


def _norm(word: str) -> str:
    w = _DIAC.sub("", word.lower())
    w = re.sub("[إأآا]", "ا", w).replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    for p in ("وال", "بال", "كال", "فال", "لل", "ال"):
        if w.startswith(p) and len(w) - len(p) >= 3:
            w = w[len(p):]
            break
    else:  # attached prepositions/conjunctions: لمشروعي، بجدة، وسعر
        if w[:1] in ("ب", "ل", "و", "ف", "ك") and len(w) >= 4:
            w = w[1:]
    for s in ("كم", "هم", "نا", "ني", "ات", "ون", "ين", "ها", "ي", "ك", "ه"):
        if w.endswith(s) and len(w) - len(s) >= 3:
            w = w[:-len(s)]
            break
    return w


def tokens(text: str) -> list[str]:
    out = []
    for raw in re.findall(r"[\w\u064B-\u065F\u0670]+", text or ""):
        if raw.lower() in _STOP or len(raw) < 2:
            continue
        out.append(_norm(raw))
    return out


def rank(query: str, items: list[dict], now: float | None = None) -> list[tuple[float, dict]]:
    """BM25 over items + small boosts for importance and recency."""
    now = now or time.time()
    q = set(tokens(query)) - _GENERIC_Q
    docs = [tokens(i["content"]) for i in items]
    n = len(docs) or 1
    avg = sum(map(len, docs)) / n or 1
    df = Counter(t for d in docs for t in set(d))
    scored = []
    for item, d in zip(items, docs):
        tf = Counter(d)
        s = 0.0
        for t in q:
            if t in tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(d) / avg))
        if s > 0:
            age_days = max(0.0, (now - float(item.get("created_at") or now)) / 86400)
            s *= 1 + 0.1 * int(item.get("importance") or 3)
            s *= 1 + 0.3 * math.exp(-age_days / 30)
        scored.append((s, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


_GENERIC_Q = {"مشروع", "خطه", "اكتب", "اريد", "ساعد", "عمل"}


# ---------------- storage ----------------
class MemoryUnavailable(RuntimeError):
    """The memory backend refused or failed. Always surfaced to the user; never swallowed."""


class MemoryDuplicate(ValueError):
    """An edit would make an item state exactly what another active item already states."""


def identity(it: dict) -> str:
    """What makes two items the same fact: who asserted it (nature), what it is about (subject key) and the exact
    normalised wording. Not a similarity: same words from another source or about another subject stay distinct."""
    it = normalise(dict(it))
    return hybrid._sha(f"{it['nature']}|{subject_key(it.get('subject'))}|{hybrid.norm_text(it.get('content') or '')}")[:32]


def stable_id(space: str, run_id: str | None, key: str) -> str:
    """Deterministic id: a retried or resumed run produces the same ids for the same facts."""
    return hybrid._sha(f"{space_hash(space)}|{run_id or ''}|{key}")[:16]


def dedupe_batch(items: list[dict]) -> list[dict]:
    """One extraction must not store the same wording twice (production 2026-11-25: a decision and the task
    summary with identical text). Same normalised content within one batch: keep the most trusted item."""
    best: dict[str, dict] = {}
    for it in items:
        k = hybrid.norm_text(it.get("content") or "")
        cur = best.get(k)
        if cur is None or (TRUST[normalise(dict(it))["nature"]], it["kind"] != "task") > \
                (TRUST[normalise(dict(cur))["nature"]], cur["kind"] != "task"):
            best[k] = it
    keep = {id(v) for v in best.values()}
    return [it for it in items if id(it) in keep]


class MemoryStore:
    """Supabase table public.memories when configured, otherwise process memory."""

    def __init__(self):
        self._mem: dict[str, list[dict]] = {}
        self.idempotent: bool | None = None  # agos_memory_add (migration 005) present; None = not known yet

    def _h(self):
        return {"apikey": sb.KEY, "Authorization": f"Bearer {sb.KEY}", "Content-Type": "application/json"}

    async def list(self, space: str) -> list[dict]:
        return await self.list_hashed(space_hash(space))

    async def list_hashed(self, sh: str) -> list[dict]:
        """Active items of one space (by its hash). Superseded items (migration 004) are kept but not listed."""
        if not sb.enabled():
            return sorted((normalise(dict(i)) for i in self._mem.get(sh, []) if i.get("status", "active") == "active"),
                          key=lambda i: -i["created_at"])
        async with egress.infra_client(timeout=15) as c:
            r = await c.get(f"{sb.URL}/rest/v1/{TABLE}", headers=self._h(),
                            params={"space": f"eq.{sh}", "order": "created_at.desc", "limit": str(MAX_ITEMS),
                                    "status": "eq.active",
                                    "select": "id,kind,content,run_id,importance,created_at," + ",".join(META)})
            if r.status_code == 400 and "does not exist" in r.text:  # 004 not applied: no lifecycle column yet
                r = await c.get(f"{sb.URL}/rest/v1/{TABLE}", headers=self._h(),
                                params={"space": f"eq.{sh}", "order": "created_at.desc", "limit": str(MAX_ITEMS),
                                        "select": "id,kind,content,run_id,importance,created_at," + ",".join(META)})
            if r.status_code == 400 and "does not exist" in r.text:  # table not migrated yet: read legacy rows
                r = await c.get(f"{sb.URL}/rest/v1/{TABLE}", headers=self._h(),
                                params={"space": f"eq.{sh}", "order": "created_at.desc", "limit": str(MAX_ITEMS),
                                        "select": "id,kind,content,run_id,importance,created_at"})
        if r.status_code != 200:
            raise MemoryUnavailable(f"memory list failed: {r.status_code} {r.text[:200]}")
        rows = r.json()
        for row in rows:  # timestamptz -> epoch seconds; legacy rows have no provenance -> unverified
            row["created_at"] = _epoch(row["created_at"])
            normalise(row)
        return rows

    async def add(self, space: str, items: list[dict]) -> dict[str, dict]:
        """Store a batch once. Returns, per requested id, {"id": the stored id, "inserted": bool}: inserted False
        means the same fact (identity(): nature + subject + normalised content) or the same id (a retry) was
        already stored, and `id` is that row's. Postgres with 005: one atomic call (agos_memory_add), concurrent
        writers of the same fact serialise on the unique index. Without 005: deterministic ids + on_conflict=id,
        so a retry of the same run still cannot duplicate. Raises MemoryUnavailable, never reports a write that
        did not happen."""
        if not items:
            return {}
        sh = space_hash(space)
        for i in items:
            i.setdefault("content_key", identity(i))
        if not sb.enabled():
            mem = self._mem.setdefault(sh, [])
            out = {}
            for i in items:
                same = next((m for m in mem if m["id"] == i["id"] or (m.get("status", "active") == "active"
                                                                        and m.get("content_key") == i["content_key"])), None)
                if same is None:
                    mem.append(i)
                out[i["id"]] = {"id": (same or i)["id"], "inserted": same is None}
            return out
        rows = [{**{k: i.get(k) for k in ("id", "kind", "content", "run_id", "importance", "content_key") + META},
                 "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(i["created_at"]))} for i in items]
        async with egress.infra_client(timeout=15) as c:
            if self.idempotent is not False:
                r = await c.post(f"{sb.URL}/rest/v1/rpc/agos_memory_add", headers=self._h(),
                                 json={"p_space": sh, "p_rows": rows})
                if r.status_code == 200:
                    self.idempotent = True
                    return {x["req_id"]: {"id": x["id"], "inserted": x["inserted"]} for x in r.json()}
                if r.status_code == 404 and ("PGRST202" in r.text or "agos_memory_add" in r.text):
                    self.idempotent = False  # 005 not applied: the fallback below
                else:
                    raise MemoryUnavailable(f"memory add failed: {r.status_code} {r.text[:200]}")
            legacy = [{k: v for k, v in row.items() if k != "content_key"} | {"space": sh} for row in rows]
            r = await c.post(f"{sb.URL}/rest/v1/{TABLE}?on_conflict=id", json=legacy,
                             headers={**self._h(), "Prefer": "resolution=ignore-duplicates,return=representation"})
        if r.status_code >= 300:
            raise MemoryUnavailable(f"memory add failed: {r.status_code} {r.text[:200]}")
        stored = {x["id"] for x in r.json()}
        return {i["id"]: {"id": i["id"], "inserted": i["id"] in stored} for i in items}

    async def by_run(self, space: str, run_id: str) -> list[dict]:
        """Every item (any status) a run already stored: what a resumed or retried run must not extract again."""
        sh = space_hash(space)
        if not run_id:
            return []
        if not sb.enabled():
            return [normalise(dict(i)) for i in self._mem.get(sh, []) if i.get("run_id") == run_id]
        async with egress.infra_client(timeout=15) as c:
            r = await c.get(f"{sb.URL}/rest/v1/{TABLE}", headers=self._h(),
                            params={"space": f"eq.{sh}", "run_id": f"eq.{run_id}", "order": "created_at.asc",
                                    "select": "id,kind,content,run_id,importance,created_at," + ",".join(META)})
        if r.status_code != 200:
            raise MemoryUnavailable(f"memory read failed: {r.status_code} {r.text[:200]}")
        rows = r.json()
        for row in rows:
            row["created_at"] = _epoch(row["created_at"])
            normalise(row)
        return rows

    async def delete(self, space: str, ids: list[str]) -> int:
        if isinstance(ids, str):
            ids = [ids]
        ids = [i for i in ids if valid_id(i)]
        if not ids:
            return 0
        sh = space_hash(space)
        await hybrid.HYBRID.forget(sh, ids)  # Postgres: on delete cascade; local backend: explicit
        if not sb.enabled():
            before = len(self._mem.get(sh, []))
            self._mem[sh] = [i for i in self._mem.get(sh, []) if i["id"] not in ids]
            return before - len(self._mem[sh])
        async with egress.infra_client(timeout=15) as c:
            r = await c.delete(f"{sb.URL}/rest/v1/{TABLE}", headers={**self._h(), "Prefer": "return=representation"},
                               params={"space": f"eq.{sh}", "id": f"in.({','.join(ids)})"})
        if r.status_code != 200:
            raise MemoryUnavailable(f"memory delete failed: {r.status_code} {r.text[:200]}")
        return len(r.json())

    async def update(self, space: str, item_id: str, changes: dict) -> dict | None:
        """User edit from the memory panel. Returns the updated item or None if not found."""
        if not valid_id(item_id):
            return None
        changes = {k: v for k, v in changes.items() if k in ("content", "nature", "subject")}
        sh = space_hash(space)
        if not sb.enabled():
            for it in self._mem.get(sh, []):
                if it["id"] == item_id:
                    key = identity({**it, **changes})
                    if any(o is not it and o.get("status", "active") == "active" and o.get("content_key") == key
                           for o in self._mem[sh]):
                        raise MemoryDuplicate(item_id)
                    it.update(changes, content_key=key)
                    await hybrid.HYBRID.index(sh, [dict(it)], edited=True)  # edited text: new vector, new links
                    return normalise(dict(it))
            return None
        async with egress.infra_client(timeout=15) as c:
            params = {"space": f"eq.{sh}", "id": f"eq.{item_id}"}
            r = await c.get(f"{sb.URL}/rest/v1/{TABLE}", headers=self._h(),
                            params={**params, "select": "kind,content," + ",".join(META)})
            if r.status_code != 200:
                raise MemoryUnavailable(f"memory update failed: {r.status_code} {r.text[:200]}")
            if not r.json():
                return None
            body = {**changes, "content_key": identity({**r.json()[0], **changes})}
            hdr = {**self._h(), "Prefer": "return=representation"}
            r = await c.patch(f"{sb.URL}/rest/v1/{TABLE}", headers=hdr, params=params, json=body)
            if r.status_code == 400 and "content_key" in r.text:  # 005 not applied
                r = await c.patch(f"{sb.URL}/rest/v1/{TABLE}", headers=hdr, params=params, json=changes)
        if r.status_code == 409:  # 23505: another active item already states exactly this
            raise MemoryDuplicate(item_id)
        if r.status_code != 200:
            raise MemoryUnavailable(f"memory update failed: {r.status_code} {r.text[:200]}")
        if not r.json():
            return None
        row = r.json()[0]
        row.pop("space", None)
        row.pop("content_key", None)
        row["created_at"] = _epoch(row["created_at"])
        await hybrid.HYBRID.index(sh, [dict(row)], edited=True)  # edited text: new vector, new links
        return normalise(row)

    def set_local_status(self, sh: str, item_id: str, status: str, by: str | None) -> bool:
        for it in self._mem.get(sh, []):
            if it["id"] == item_id:
                it["status"], it["superseded_by"] = status, by
                return True
        return False

    async def clear(self, space: str) -> int:
        sh = space_hash(space)
        await hybrid.HYBRID.clear(sh)
        if not sb.enabled():
            return len(self._mem.pop(sh, []))
        async with egress.infra_client(timeout=15) as c:
            r = await c.delete(f"{sb.URL}/rest/v1/{TABLE}", headers={**self._h(), "Prefer": "return=representation"},
                               params={"space": f"eq.{sh}"})
        if r.status_code != 200:
            raise MemoryUnavailable(f"memory clear failed: {r.status_code} {r.text[:200]}")
        return len(r.json())


META = ("nature", "subject", "evidence", "source_goal")


def normalise(it: dict) -> dict:
    if it.get("nature") not in NATURES:
        it["nature"] = "unverified"
    for k in ("subject", "evidence", "source_goal"):
        it.setdefault(k, None)
    it["confidence"] = CONFIDENCE[it["nature"]]
    return it


def valid_id(i) -> bool:
    return isinstance(i, str) and 0 < len(i) <= 64 and all(ch.isalnum() or ch in "_-" for ch in i)


def _epoch(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    from datetime import datetime
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()


STORE = MemoryStore()


# ---------------- recall ----------------
_GENERIC = set(tokens("مشروع مشروعي شركة شركتي متجر متجري عمل نشاط خطة دراسة"))


def subject_key(subject: str | None) -> str:
    return " ".join(sorted(set(tokens(subject or "")) - _GENERIC))


def _subject_hits(goal: str, items: list[dict]) -> set[str]:
    """Subjects explicitly named in the goal (by their distinctive words)."""
    g = set(tokens(goal))
    hits = set()
    for it in items:
        key = subject_key(it.get("subject"))
        if key and set(key.split()) & g:
            hits.add(key)
    return hits


RRF_K = 60  # reciprocal rank fusion constant (Cormack et al. 2009): robust to signals on different scales


def fuse(goal: str, items: list[dict], signals: dict, limit: int) -> list[tuple[float, dict]]:
    """Hybrid ranking: lexical BM25, vector similarity and graph proximity, fused by reciprocal rank. An item enters
    only through a signal that clears its own threshold (BM25 > 0.5, cosine >= the model's minimum, or a graph path
    of at most two hops from an entity the goal names). Each returned item carries `why`: which signals found it."""
    lex = [(sc, it) for sc, it in rank(goal, items) if sc > 0.5]
    by_id = {it["id"]: it for it in items}
    vec = sorted(((v["vector"], by_id[i]) for i, v in signals.items() if i in by_id and "vector" in v), key=lambda x: -x[0])
    gra = sorted(((v["graph"]["hops"], by_id[i]) for i, v in signals.items() if i in by_id and "graph" in v),
                 key=lambda x: x[0])
    score: dict[str, float] = {}
    why: dict[str, dict] = {}
    for name, lst in (("lexical", lex), ("vector", vec), ("graph", gra)):
        for r, (val, it) in enumerate(lst):
            score[it["id"]] = score.get(it["id"], 0.0) + 1.0 / (RRF_K + r + 1)
            why.setdefault(it["id"], {})[name] = (signals[it["id"]]["graph"] if name == "graph" else round(float(val), 3))
    out = [(sc, {**by_id[i], "why": why[i]}) for i, sc in score.items()]
    out.sort(key=lambda x: (-x[0], -int(x[1].get("importance") or 3)))
    return out[:limit]


def recall(goal: str, items: list[dict], scenario: bool = False, signals: dict | None = None) -> list[dict]:
    """Relevant items for this goal, never mixing projects and never letting test data pose as the user's.

    `signals` (app/memory_hybrid.py): vector and graph evidence per item id. Without it recall is lexical only.
    The isolation rules below apply to every signal: a vector or graph hit from another project or from test data
    is dropped exactly like a lexical one.

    - Scenario items are recalled only when the current request is itself a scenario/test, or names them.
    - If the goal names a subject, items about *other* subjects are dropped, unless the knowledge graph links them
      to it (at most two hops) and they are not another of the user's projects.
    - If it names none and the user has several projects, we do not guess which one "my project" means.
    """
    items = [normalise(dict(i)) for i in items]
    scenario = scenario or bool(_HYPO.search(goal or ""))
    focus = _subject_hits(goal, items)
    projects = {subject_key(i.get("subject")) for i in items if i["kind"] == "project" and i.get("subject")}
    linked = {i for i, v in (signals or {}).items() if isinstance(v, dict) and "graph" in v}

    def allowed(it):
        key = subject_key(it.get("subject"))
        if focus and key and key not in focus:
            # a different subject: allowed only when the graph links it to what the goal names (a supplier, a
            # place, a competitor of this project), and never when it is another of the user's projects
            if key in projects or it["id"] not in linked:
                return False
        if it["nature"] == "scenario" and not scenario:
            return False  # test data stays out of real work; only a test/hypothetical request may use it
        return True

    pool = [i for i in items if allowed(i)]
    real_subjects = {subject_key(i.get("subject")) for i in pool
                     if i["kind"] == "project" and i["nature"] in USER_NATURES and subject_key(i.get("subject"))}
    picked: dict[str, dict] = {}
    hyb = {k: v for k, v in (signals or {}).items() if not k.startswith("_")}
    if hyb:
        for _, it in fuse(goal, [i for i in pool if i["kind"] != "task"], hyb, RECALL_LIMIT):
            picked[it["id"]] = it
        for _, it in fuse(goal, [i for i in pool if i["kind"] == "task"], hyb, 2):
            picked[it["id"]] = it
    else:
        for s, it in rank(goal, [i for i in pool if i["kind"] != "task"])[:RECALL_LIMIT]:
            if s > 0.5:
                picked[it["id"]] = it
        for s, it in rank(goal, [i for i in pool if i["kind"] == "task"])[:2]:
            if s > 0.5:
                picked[it["id"]] = it
    if _FOLLOW.search(goal or "") or len(real_subjects) == 1:  # a continuation, or the user's one project in progress
        for it in [i for i in pool if i["kind"] == "task"][:RECENT_TASKS]:  # follow-ups ("كمّل"، "طوّرها")
            picked[it["id"]] = it
    for it in sorted((i for i in pool if i["kind"] == "profile" and i["nature"] in USER_NATURES),
                     key=lambda i: -int(i.get("importance") or 3))[:3]:
        picked[it["id"]] = it
    # "مشروعي": add the user's own project facts only when it is unambiguous which project is meant.
    if focus or len(real_subjects) == 1:
        own = [i for i in pool if i["kind"] == "project" and i["nature"] in USER_NATURES]
        for it in sorted(own, key=lambda i: (-int(i.get("importance") or 3), -float(i.get("created_at") or 0)))[:3]:
            picked[it["id"]] = it
    out = list(picked.values())
    ids = {i["id"] for i in out}
    clash = [c for c in (signals or {}).get("_conflicts") or [] if c.get("src") in ids or c.get("dst") in ids]
    if clash:  # a likely contradiction is shown, never silently resolved
        by = {i["id"]: i for i in pool}
        pairs = ["«" + by[c["src"]]["content"][:120] + "» مقابل «" + by[c["dst"]]["content"][:120] + "»"
                 for c in clash if c.get("src") in by and c.get("dst") in by][:3]
        if pairs:
            out.append({"id": "_conflict", "kind": "note", "nature": "unverified", "subject": None, "evidence": None,
                        "source_goal": None, "run_id": None, "importance": 5, "created_at": time.time(),
                        "content": "في الذاكرة معلومات متعارضة على الأرجح: " + "؛ ".join(pairs)
                                   + ". لا تعتمد أيًا منها دون تأكيد، واذكر التعارض إن احتجتها."})
    if not focus and len(real_subjects) > 1:
        out = [i for i in out if not (i["kind"] == "project" and subject_key(i.get("subject")))]
        names = sorted({i.get("subject") for i in pool if i["kind"] == "project" and i["nature"] in USER_NATURES
                        and i.get("subject")})
        out.append({"id": "_ambiguous", "kind": "note", "nature": "unverified", "subject": None, "evidence": None,
                    "source_goal": None, "run_id": None, "importance": 5, "created_at": time.time(),
                    "content": "للمستخدم أكثر من مشروع في الذاكرة (" + "، ".join(names) + ") والطلب لا يحدد أيها؛ "
                               "لا تفترض واحدًا منها، واطلب التوضيح أو اجعل الجواب عامًا."})
    return out


LABEL = {"profile": "عن المستخدم", "project": "مشروع", "decision": "قرار", "finding": "معلومة",
         "task": "مهمة سابقة", "note": "تنبيه"}

SECTIONS = [
    (USER_NATURES, "حقائق صرّح بها المستخدم نفسه (يجوز نسبتها إليه، مع ذكر أنها من مهمة سابقة إن لزم)"),
    (("external_source",), "معلومات من مصادر خارجية (انسبها إلى مصدرها المذكور، لا إلى المستخدم، وقد تكون تغيّرت منذ تاريخها)"),
    (("task_output",), "نتائج وتوصيات من مهام سابقة (ليست تصريحات من المستخدم: لا تقل «مشروعك» أو «قررتَ» بسببها؛ قل «في مهمة سابقة ورد أن...»)"),
    (("inferred", "assumption"), "استنتاجات وافتراضات وتقديرات (تبقى افتراضات: اذكر أنها تقديرية ولا تبنِ عليها كأنها حقائق)"),
    (("scenario",), "بيانات اختبارية أو سيناريو افتراضي (ليست بيانات المستخدم إطلاقًا: لا تنسبها إليه ولا تطلب منه بيانات حقيقية بناءً عليها)"),
    (("unverified",), "معلومات قديمة مصدرها غير مؤكد (لا تنسبها للمستخدم؛ اذكر أنها غير مؤكدة أو اطلب التأكيد إن احتجتها)"),
]

CONTEXT_HEADER = ("سياق من ذاكرة المنسق. كل سطر موسوم بطبيعته ومصدره، ولا يعني وجوده أنه حقيقة عن المستخدم. "
                  "الطلب الحالي يتقدم على الذاكرة عند التعارض. عند نقل أي معلومة إلى وكيل أو إلى الجواب، انقل وسمها معها.")


def _line(it: dict) -> str:
    date = time.strftime("%Y-%m-%d", time.gmtime(float(it.get("created_at") or time.time())))
    tags = [LABEL.get(it["kind"], it["kind"])]
    if it.get("subject"):
        tags.append(f"موضوع: {it['subject']}")
    if it.get("run_id"):
        tags.append(f"مهمة {it['run_id']} · {date}")
    line = f"- [{' · '.join(tags)}] {it['content']}"
    if it.get("evidence") and it["nature"] == "external_source":
        line += f" (المصدر: {it['evidence'][:200]})"
    elif it.get("evidence"):
        line += f" (نص المستخدم: «{it['evidence'][:160]}»)"
    return line


def render_context(items: list[dict]) -> str:
    items = [normalise(dict(i)) for i in items]
    out, used = [CONTEXT_HEADER], 0
    notes = [i for i in items if i["kind"] == "note"]
    for n in notes:
        out.append(f"تنبيه: {n['content']}")
    for natures, title in SECTIONS:
        group = [i for i in items if i["nature"] in natures and i["kind"] != "note"]
        if not group:
            continue
        lines = []
        for it in group:
            line = _line(it)
            if used + len(line) > CONTEXT_BUDGET:
                break
            lines.append(line)
            used += len(line)
        if lines:
            out.append(f"### {title}\n" + "\n".join(lines))
    return "\n\n".join(out)


# ---------------- extraction ----------------
EXTRACT = """أنت مسؤول ذاكرة المنسق. بعد انتهاء مهمة، استخرج ما يستحق التذكر في مهام قادمة، مع تحديد طبيعة كل معلومة ومصدرها بدقة.
أعد JSON فقط:
{"task_summary": "سطر واحد: ماذا طُلب وما الخلاصة (أرقام مهمة إن وجدت)",
 "scenario": false,
 "add": [{"kind": "profile|project|decision|finding", "nature": "user_stated|external_source|task_output|inferred|assumption|scenario",
          "subject": "اسم قصير للمشروع أو الموضوع الذي تخصه المعلومة، أو null", "evidence": "user_stated: اقتباس حرفي من طلب المستخدم. external_source: رابط المصدر كما ورد في الجواب",
          "content": "جملة واحدة مستقلة مفهومة وحدها", "importance": 1-5,
          "entities": [{"name": "اسم كيان ورد في المعلومة", "type": "project|person|organization|place|product|topic"}],
          "relations": [{"s": "كيان", "r": "علاقة قصيرة مثل يملك أو يقع_في أو ميزانيته", "o": "كيان أو قيمة"}]}],
 "supersede": ["معرفات عناصر قديمة صارت خاطئة أو حلّ محلها عنصر جديد عن نفس الموضوع"]}
الطبيعة:
- user_stated: قالها المستخدم صراحة عن نفسه أو مشروعه في طلبه. يجب أن تضع في evidence نصه الحرفي.
- external_source: معلومة مأخوذة من مصدر خارجي (موقع، تقرير) ورد رابطه في الجواب. ضع الرابط في evidence.
- inferred: استنتاج عن المستخدم أو مشروعه لم يصرّح به حرفيًا.
- task_output: نتيجة أو توصية أو حساب أنتجه الفريق في الجواب (ليست قرارًا من المستخدم ولا معلومة عنه).
- assumption: تقدير أو افتراض أو رقم تقريبي، سواء من المستخدم أو من الفريق.
- scenario: الطلب مثال أو اختبار أو سيناريو افتراضي أو «لنفترض»، وليس وصفًا لواقع المستخدم.
scenario=true إن كان الطلب كله اختبارًا أو مثالًا أو سيناريو افتراضيًا؛ عندها كل العناصر scenario.
الأنواع: profile = من هو المستخدم نفسه وتفضيلاته (فقط إن قالها هو). project = مشروع أو متجر أو منتج ومعطياته (اسمه، مدينته، ميزانيته) حتى لو كان للمستخدم. decision = قرار اتخذه المستخدم نفسه (توصيات الفريق ليست قرارات). finding = معلومة مفيدة مع مصدرها.
قواعد: اكتب task_summary وcontent بلغة طلب المستخدم. 0 إلى 6 عناصر، الأهم أولًا. لا تكرر ما في الذاكرة الحالية بنفس المعنى. لا تحفظ معلومات عامة بديهية، ولا تحفظ عبارات «لم نجد / لا تتوفر معلومات».
لا تحفظ أبدًا مفاتيح أو كلمات مرور أو بيانات دفع أو أرقام هويات. إن شككت في الطبيعة فاختر الأضعف (task_output أو assumption).
entities وrelations اختيارية: ضع فقط كيانات مذكورة نصًا في المعلومة نفسها (لا تخترع)، وعلاقات بين كيانين منها."""


def _clean(text: str) -> str | None:
    text = " ".join(str(text or "").split())[:400]
    if len(text) < 8 or _SECRET.search(text):
        return None
    return text


def _flat(text: str) -> str:
    return " ".join(_norm(w) for w in re.findall(r"[\w\u064B-\u065F\u0670]+", text or ""))


_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _nums(text: str) -> set[str]:
    """Numbers in a text, normalised so that 35,000 / ٣٥٠٠٠ / 35 ألف compare equal."""
    out = set()
    for m in re.finditer(r"(\d[\d,٬]*(?:\.\d+)?)\s*(ألف|الف|آلاف|مليون)?", (text or "").translate(_DIGITS)):
        n = m.group(1).replace(",", "").replace("٬", "")
        out.add(n)
        if m.group(2):
            mult = 1_000_000 if m.group(2) == "مليون" else 1000
            v = float(n) * mult
            out.add(str(int(v)) if v == int(v) else str(v))
    return out


def is_scenario_request(goal: str) -> bool:
    return bool(_HYPO.search(goal or ""))


# "Nothing found" is not knowledge: remembering it only crowds out real items.
_EMPTY = re.compile(r"(لا\s+(أملك|املك|تتوفر|تتوافر|توجد|يوجد|تتاح)\s+(لدي\s+|لدينا\s+)?(أي\s+)?(معلومات|بيانات)"
                    r"|لم\s+(أجد|نجد|يجد|يتم\s+العثور|تتوفر|تتوافر|تُذكر|تذكر)\b|^غير\s+متاح|^غير\s+معروف"
                    r"|\bno\s+(information|data)\b|\bnot\s+(found|available)\b|\bunknown\b)", re.I)


def classify(a: dict, goal: str, scenario: bool, result: str = "") -> dict | None:
    """Turn one proposed item into a stored item, enforcing provenance rules in code rather than trusting the model.

    - In a scenario/test run, everything is scenario. Full stop.
    - user_stated needs evidence that really appears in the user's request, and every number in the
      content must appear in that request; otherwise it is downgraded to task_output.
    - Estimates stay assumptions. profile/decision can only come from the user.
    """
    content = _clean(a.get("content"))
    if not content or _EMPTY.search(content):
        return None
    kind = a.get("kind") if a.get("kind") in KINDS[:-1] else "finding"
    if kind == "profile" and a.get("subject") not in (None, "null", ""):
        kind = "project"  # about a named store/product/project, not about the person
    nature = a.get("nature") if a.get("nature") in ("user_stated", "external_source", "task_output", "inferred",
                                                     "assumption", "scenario") else "task_output"
    evidence = _clean(str(a.get("evidence") or "").strip(" \"'«»“”")) if nature in ("user_stated", "external_source") else None
    if scenario:
        nature, evidence = "scenario", None
    elif nature == "external_source":
        urls = _URL.findall(evidence or "")
        if not urls or urls[0].rstrip(".,") not in (result or ""):  # the source must really be in the answer
            nature, evidence = "task_output", None
        else:
            evidence = urls[0].rstrip(".,")[:300]
    elif nature == "user_stated":
        backed = evidence and _flat(evidence) and _flat(evidence) in _flat(goal)
        if not backed or not _nums(content) <= _nums(goal):
            nature, evidence = "task_output", None
    if nature in ("task_output", "user_stated") and _ESTIMATE.search(content):
        nature = "assumption"  # an estimate stays an estimate, even the user's own (evidence kept)
    if kind in ("profile", "decision") and nature not in USER_NATURES:
        if kind == "profile":
            return None  # facts about the user must come from the user
        kind = "finding"  # a team recommendation is not the user's decision
    subject = _clean(a.get("subject")) if a.get("subject") not in (None, "null", "") else None
    try:
        imp = min(5, max(1, int(a.get("importance") or 3)))
    except (TypeError, ValueError):
        imp = 3
    return {"kind": kind, "nature": nature, "subject": subject[:80] if subject else None, "evidence": evidence,
            "content": content, "importance": imp}


def can_supersede(new: dict, old: dict) -> bool:
    """Weaker sources never overwrite stronger ones, test data never overwrites real data, projects never cross."""
    old = normalise(dict(old))
    if (new["nature"] == "scenario") != (old["nature"] == "scenario"):
        return False
    if subject_key(new.get("subject")) and subject_key(old.get("subject")) and \
            subject_key(new.get("subject")) != subject_key(old.get("subject")):
        return False
    return TRUST[new["nature"]] >= TRUST[old["nature"]]


async def extract_and_save(llm: LLM, space: str, run_id: str, goal: str, result: str,
                           existing: list[dict], scenario: bool = False) -> dict:
    """Distil a finished run into memory, at most once per run. A resumed or retried run (restart, disconnect,
    partial failure) finds what it already stored and only repairs the index: the model is not asked again (its
    answer would differ and duplicate the facts in other words)."""
    existing = [normalise(dict(i)) for i in existing]
    sh = space_hash(space)
    prior = await STORE.by_run(space, run_id)
    if prior:
        graph = await hybrid.HYBRID.index(sh, [i for i in prior if i.get("status", "active") == "active"] or prior)
        graph.setdefault("verified", await hybrid.HYBRID.verify(sh, prior))
        return {"saved": prior, "superseded": [], "scenario": any(i["nature"] == "scenario" for i in prior),
                "conflicts": [], "graph": graph, "resumed": True, "reaffirmed": []}
    related = [it for s, it in rank(goal + " " + result[:1500], existing)[:15] if s > 0]
    mem_list = "\n".join(f"{it['id']} [{it['nature']}{' · ' + it['subject'] if it.get('subject') else ''}]: {it['content']}"
                         for it in related) or "(فارغة)"
    try:
        out = await llm.chat_json([{"role": "system", "content": EXTRACT}, {"role": "user", "content":
                                   f"طلب المستخدم:\n{goal[:3000]}\n\nالجواب النهائي:\n{result[:6000]}\n\nالذاكرة الحالية ذات الصلة:\n{mem_list}"}],
                                  temperature=0.1, max_tokens=1400)
    except (ValueError, LLMError) as e:
        return {"saved": [], "superseded": [], "error": str(e)}
    scenario = scenario or is_scenario_request(goal) or out.get("scenario") is True
    now, src = time.time(), " ".join(goal.split())[:200]
    new = []
    summary = _clean(out.get("task_summary"))
    if summary:
        new.append({"kind": "task", "nature": "scenario" if scenario else "task_output", "subject": None,
                    "evidence": None, "content": summary, "importance": 3})
    proposals = []
    for a in (out.get("add") or [])[:6]:
        if isinstance(a, dict) and (c := classify(a, goal, scenario, result)):
            new.append(c)
            proposals.append((c, {"entities": a.get("entities") if isinstance(a.get("entities"), list) else [],
                                  "relations": a.get("relations") if isinstance(a.get("relations"), list) else []}))
    new = dedupe_batch(new)
    for it in new:
        it.update(run_id=run_id, created_at=now, source_goal=src)
        it["content_key"] = identity(it)
        it["id"] = stable_id(space, run_id, it["content_key"])
    known = {identity(i): i["id"] for i in existing}
    reaffirmed = [{"id": known[n["content_key"]], "content": n["content"][:200]} for n in new if n["content_key"] in known]
    new = [n for n in new if n["content_key"] not in known]  # already an active fact: not stored twice
    hints = {c["id"]: h for c, h in proposals if c in new}
    by_id = {it["id"]: it for it in existing}
    sup = []
    for i in (out.get("supersede") or []):
        old = by_id.get(str(i))
        # a supersede is honoured only if some new item about the same thing is allowed to replace it
        if old and any(n["kind"] != "task" and can_supersede(n, old) for n in new):
            sup.append(old["id"])
    stored = await STORE.add(space, new)  # raises if not stored: nothing below runs on an unsaved fact
    fresh = []
    for n in new:  # a concurrent writer may have stored the same fact first: refer to its row
        got = stored.get(n["id"]) or {"id": n["id"], "inserted": False}
        if got["inserted"]:
            fresh.append(n)
        elif got["id"] != n["id"]:
            reaffirmed.append({"id": got["id"], "content": n["content"][:200]})
    new = fresh
    graph = await hybrid.HYBRID.index(sh, new, hints)
    graph.setdefault("verified", await hybrid.HYBRID.verify(sh, new))  # index() reads back what it wrote
    conflicts = await hybrid.HYBRID.conflicts(sh, new, [i for i in existing if i["id"] not in sup])
    replacement = next((n["id"] for n in new if n["kind"] != "task"), None)
    if sup and not replacement:
        sup = []  # the replacement already existed (reaffirmed) or was not stored: keep the old item active
    if sup and not await hybrid.HYBRID.supersede(sh, sup, replacement):
        await STORE.delete(space, sup)  # no lifecycle (migration 004 not applied): the old behaviour
    overflow = len(existing) - len(sup) + len(new) - MAX_ITEMS
    if overflow > 0:  # prune least trusted, least important, oldest first
        keep_out = sorted((i for i in existing if i["id"] not in sup),
                          key=lambda i: (TRUST[i["nature"]], int(i.get("importance") or 3),
                                         float(i.get("created_at") or 0)))[:overflow]
        await STORE.delete(space, [i["id"] for i in keep_out])
    return {"saved": new, "superseded": sup, "scenario": scenario, "conflicts": conflicts, "graph": graph,
            "resumed": False, "reaffirmed": reaffirmed}
