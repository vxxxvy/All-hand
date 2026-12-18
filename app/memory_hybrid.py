"""Hybrid memory: a vector index and a knowledge graph over the orchestrator's memory items (public.memories).

app/memory.py keeps what it always did: provenance (nature, evidence, subject), the rules that stop test data or a
weak source posing as the user's facts, and the lexical BM25 ranking. This module adds the two signals BM25 cannot
give, and the orchestrator and every agent reach all three through app/memory.py only (one memory layer):

- Vector memory: every item is embedded with a local multilingual model (no network, no cost) and stored in
  public.memory_vectors (pgvector, HNSW cosine). Recall asks for the nearest items to the goal: "ميزانية التسويق"
  finds "الحملة الإعلانية 5000 ريال" although they share no word.
- Graph memory: entities (projects, people, organisations, places, products, topics, sources, runs) in
  public.memory_entities and typed edges in public.memory_edges (item -about-> project, item -cites-> source,
  item -mentions-> entity, entity -relation-> entity, item -supersedes-> item, item -conflicts_with-> item). Recall
  finds the entities a goal names and walks up to two hops: items about the same project, decision or source come
  back even when neither words nor vectors match.
- Lifecycle: a superseded item is kept with status `superseded` and an edge to its replacement (it leaves recall and
  the panel but its history stays); a likely contradiction (same subject, very similar meaning, different numbers)
  becomes a `conflicts_with` edge and is shown to the planner, never silently resolved.

Deterministic first: entities come from the item's own subject, its evidence URL, its run and the names already in
the graph; the model may propose extra entities and relations at extraction time, which are validated and carry
the confidence of the item's nature (they cannot raise it).

Backends: Postgres through PostgREST (migration 004) in production; a process-local backend when no database is
configured (development and tests; /health says it is not durable). If 004 is not applied the layer is "off",
recall stays BM25, and /health says why. Spaces never mix: every read and write takes the space hash.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import threading
import time
from urllib.parse import urlparse

import httpx

from . import egress

from . import store as sb

DIM = 384
FAST_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
HASH_MODEL = "hash-ngram-v1"
# Thresholds are per model: cosine scores of a neural model and of hashed n-grams are not on the same scale.
RECALL_MIN = {FAST_MODEL: 0.42, HASH_MODEL: 0.30}
CONFLICT_MIN = {FAST_MODEL: 0.80, HASH_MODEL: 0.70}
VECTOR_K = 20
GRAPH_DEPTH = 2
BACKFILL_BATCH = 64
ENTITY_TYPES = ("project", "person", "organization", "place", "product", "topic", "source", "run")
MAX_NAME = 80
MAX_REL = 40
_SECRETISH = re.compile(r"(sk-[A-Za-z0-9_\-]{10,}|eyJ[A-Za-z0-9_\-]{20,}|password|كلمة المرور|كلمة السر)", re.I)
_URL = re.compile(r"https?://[^\s)\]}>\"'،]+")


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()


# ============================================================ embedders
_DIAC = re.compile(r"[\u064B-\u065F\u0670\u0640]")


def norm_text(s: str) -> str:
    """Arabic-aware normalisation shared by entity identity and the hash embedder (same rules as memory._norm)."""
    s = _DIAC.sub("", (s or "").lower())
    s = re.sub("[إأآا]", "ا", s).replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    words = []
    for w in re.findall(r"[\w\u064B-\u065F\u0670]+", s):
        for p in ("وال", "بال", "كال", "فال", "لل", "ال"):
            if w.startswith(p) and len(w) - len(p) >= 3:
                w = w[len(p):]
                break
        words.append(w)
    return " ".join(words)


class HashEmbedder:
    """Deterministic, offline fallback: signed feature hashing of words and character 3-grams. Lexical-semantic
    (shared roots and spellings), not a neural model; used when the model is unavailable, and in unit tests."""
    name = HASH_MODEL
    dim = DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * DIM
            n = norm_text(t)
            feats = n.split() + [f"#{w[i:i + 3]}" for w in n.split() for i in range(max(1, len(w) - 2))]
            for f in feats:
                h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
                v[h % DIM] += 1.0 if (h >> 32) & 1 else -1.0
            out.append(_unit(v))
        return out


class FastEmbedder:
    """paraphrase-multilingual-MiniLM-L12-v2 through fastembed (ONNX Runtime, CPU). 384 dimensions, Arabic and 50
    other languages. The Docker image bakes the model in (AGOS_EMBED_CACHE), so no network is needed at run time."""
    name = FAST_MODEL
    dim = DIM

    def __init__(self):
        from fastembed import TextEmbedding  # noqa: PLC0415  optional dependency
        cache = os.environ.get("AGOS_EMBED_CACHE") or None
        self._m = TextEmbedding(FAST_MODEL, cache_dir=cache, threads=int(os.environ.get("AGOS_EMBED_THREADS", "2")))
        self._lock = threading.Lock()  # one ONNX session; calls are serialised

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:
            return [_unit([float(x) for x in v]) for v in self._m.embed(list(texts))]


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))  # both are unit vectors


_EMB: dict = {"obj": None, "reason": "", "tried": False}
_EMB_LOCK = threading.Lock()


def embedder():
    """AGOS_EMBEDDER: auto (default: the model if it loads, else the hash embedder, with the reason in /health),
    fastembed, hash or off."""
    with _EMB_LOCK:
        if _EMB["tried"]:
            return _EMB["obj"]
        _EMB["tried"] = True
        want = (os.environ.get("AGOS_EMBEDDER") or "auto").lower()
        if want == "off":
            _EMB["obj"], _EMB["reason"] = None, "disabled (AGOS_EMBEDDER=off)"
        elif want == "hash":
            _EMB["obj"], _EMB["reason"] = HashEmbedder(), "configured (AGOS_EMBEDDER=hash)"
        else:
            try:
                _EMB["obj"], _EMB["reason"] = FastEmbedder(), ""
            except Exception as e:  # noqa: BLE001  missing package or model: degrade, and say so
                _EMB["obj"] = HashEmbedder()
                _EMB["reason"] = f"model unavailable, using {HASH_MODEL}: {type(e).__name__}: {str(e)[:160]}"
        return _EMB["obj"]


async def embedder_async():
    """embedder() off the event loop: the first call loads the model (seconds, or a download without a baked cache),
    which must never stall every other request of the process (the owner's /api/admin/health, webhooks, runs)."""
    if _EMB["tried"]:
        return _EMB["obj"]
    return await asyncio.to_thread(embedder)


def loaded_embedder():
    """The embedder if it was already loaded, else None. Never loads it (status() must answer at once)."""
    return _EMB["obj"] if _EMB["tried"] else None


def reset_embedder():
    with _EMB_LOCK:
        _EMB.update(obj=None, reason="", tried=False)


async def embed(texts: list[str]) -> list[list[float]] | None:
    e = await embedder_async()
    if e is None or not texts:
        return None
    return await asyncio.to_thread(e.embed, texts)


# ============================================================ graph extraction (deterministic)
def entity_id(space: str, type_: str, name: str) -> str:
    return "e_" + _sha(f"{space}|{type_}|{norm_text(name)}")[:20]


def edge_id(space: str, src: str, rel: str, dst: str) -> str:
    return "g_" + _sha(f"{space}|{src}|{rel}|{dst}")[:20]


def clean_name(s) -> str | None:
    s = " ".join(str(s or "").split())[:MAX_NAME]
    if len(norm_text(s)) < 2 or _SECRETISH.search(s) or _URL.search(s):
        return None
    return s


def clean_rel(s) -> str | None:
    s = re.sub(r"\s+", "_", str(s or "").strip().lower())[:MAX_REL]
    return s if re.fullmatch(r"[\w\u064B-\u065F\u0670]{2,40}", s) else None


def domain(url: str) -> str | None:
    try:
        h = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    return h[4:] if h.startswith("www.") else (h or None)


def item_text(it: dict) -> str:
    return " ".join(x for x in (it.get("subject") or "", it.get("content") or "") if x).strip()


def extract_graph(space: str, it: dict, known: list[dict], hints: dict | None = None,
                  confidence: float = 0.5) -> tuple[list[dict], list[dict]]:
    """Entities and edges one memory item asserts. `known`: the space's entities (for mention linking).
    `hints`: the extraction model's proposals for this item: {"entities": [{name, type}], "relations": [{s, r, o}]}.
    Returns (entities, edges) with deterministic ids, so re-indexing the same item is a no-op."""
    ents: dict[str, dict] = {}
    edges: dict[str, dict] = {}

    def ent(type_: str, name: str) -> str | None:
        name = clean_name(name)
        if not name or type_ not in ENTITY_TYPES:
            return None
        eid = entity_id(space, type_, name)
        ents.setdefault(eid, {"id": eid, "space": space, "type": type_, "name": name, "norm": norm_text(name)})
        return eid

    def edge(src, src_kind, rel, dst, dst_kind, conf=confidence):
        if not (src and dst and rel) or src == dst:
            return
        gid = edge_id(space, src, rel, dst)
        edges.setdefault(gid, {"id": gid, "space": space, "src": src, "src_kind": src_kind, "rel": rel, "dst": dst,
                               "dst_kind": dst_kind, "item_id": it["id"], "run_id": it.get("run_id"),
                               "confidence": round(float(conf), 3), "status": "active"})

    iid = it["id"]
    if it.get("subject"):
        # the subject is the same node as an entity already known under that name, whatever its type
        same = [e for e in known or [] if e.get("type") not in ("run", "source")
                and e.get("norm") == norm_text(clean_name(it["subject"]) or "")]
        if same:
            for e in same:
                ents.setdefault(e["id"], dict(e))
                edge(iid, "item", "about", e["id"], "entity")
        else:
            edge(iid, "item", "about", ent("project" if it.get("kind") == "project" else "topic", it["subject"]), "entity")
    for u in _URL.findall(it.get("evidence") or ""):
        if d := domain(u):
            edge(iid, "item", "cites", ent("source", d), "entity")
    if it.get("run_id"):
        edge(iid, "item", "from_run", ent("run", str(it["run_id"])), "entity", 1.0)
    # mention linking: an entity already in the graph whose every word occurs in the item
    words = set(norm_text(item_text(it)).split())
    for e in known or []:
        if e.get("type") in ("run", "source"):
            continue
        toks = (e.get("norm") or "").split()
        if toks and all(len(t) >= 3 for t in toks) and set(toks) <= words:
            edge(iid, "item", "mentions", e["id"], "entity")
            ents.setdefault(e["id"], dict(e))
    for h in (hints or {}).get("entities") or []:
        if isinstance(h, dict):
            edge(iid, "item", "mentions", ent(str(h.get("type") or "topic").lower(), h.get("name")), "entity")
    for r in (hints or {}).get("relations") or []:
        if not isinstance(r, dict):
            continue
        rel = clean_rel(r.get("r"))
        s = ent(str(r.get("st") or "topic").lower(), r.get("s"))
        o = ent(str(r.get("ot") or "topic").lower(), r.get("o"))
        if rel and s and o:
            edge(s, "entity", rel, o, "entity")
            edge(iid, "item", "mentions", s, "entity")
            edge(iid, "item", "mentions", o, "entity")
    return list(ents.values()), list(edges.values())


def goal_seeds(goal: str, known: list[dict]) -> list[dict]:
    """Entities a goal names: every word of the entity's normalised name occurs in the goal."""
    words = set(norm_text(goal).split())
    out = []
    for e in known or []:
        toks = (e.get("norm") or "").split()
        if e.get("type") != "run" and toks and all(len(t) >= 2 for t in toks) and set(toks) <= words:
            out.append(e)
    return out


_NUMS = re.compile(r"\d[\d,٬.]*")
_DIG = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def numbers(text: str) -> set[str]:
    return {n.replace(",", "").replace("٬", "").rstrip(".") for n in _NUMS.findall((text or "").translate(_DIG))}


# ============================================================ backends
# edges that record an item's history (app/memory.py supersede / conflicts), not what its text says: kept on an edit
LIFECYCLE_RELS = ("supersedes", "conflicts_with")


class Unavailable(RuntimeError):
    pass


class LocalBackend:
    """Process memory, for development and tests only (not durable; /health says so)."""
    name = "local"
    durable = False

    def __init__(self):
        self.vec: dict[str, dict[tuple, dict]] = {}
        self.ent: dict[str, dict[str, dict]] = {}
        self.edg: dict[str, dict[str, dict]] = {}
        self.status: dict[str, dict[str, dict]] = {}

    async def probe(self) -> tuple[bool, str]:
        return True, ""

    async def vector_shas(self, space, model, ids):
        v = self.vec.get(space, {})
        return {i: v[(i, model)]["content_sha"] for i in ids if (i, model) in v}

    async def put_vectors(self, space, rows):
        for r in rows:
            self.vec.setdefault(space, {})[(r["item_id"], r["model"])] = dict(r)

    async def match(self, space, model, q, k):
        inactive = {i for i, s in self.status.get(space, {}).items() if s["status"] != "active"}
        scored = [(r["item_id"], cosine(q, r["embedding"])) for (i, m), r in self.vec.get(space, {}).items()
                  if m == model and i not in inactive]
        return sorted(scored, key=lambda x: -x[1])[:k]

    async def put_entities(self, space, ents):
        for e in ents:
            self.ent.setdefault(space, {}).setdefault(e["id"], dict(e))

    async def entities(self, space):
        return list(self.ent.get(space, {}).values())

    async def put_edges(self, space, edges):
        for e in edges:
            self.edg.setdefault(space, {}).setdefault(e["id"], dict(e))

    async def edges(self, space, limit=1000):
        return list(self.edg.get(space, {}).values())[:limit]

    async def neighbors(self, space, seeds, depth):
        adj: dict[str, list] = {}
        for e in self.edg.get(space, {}).values():
            if e["status"] == "active":
                adj.setdefault(e["src"], []).append((e["dst"], e["dst_kind"], e["rel"]))
                adj.setdefault(e["dst"], []).append((e["src"], e["src_kind"], e["rel"]))
        seen, out, frontier = set(seeds), {}, [(s, 0) for s in seeds]
        while frontier:
            node, h = frontier.pop(0)
            if h >= min(depth, 3):
                continue
            for nxt, kind, rel in adj.get(node, []):
                if nxt not in seen:
                    seen.add(nxt)
                    out[nxt] = {"node": nxt, "kind": kind, "hops": h + 1, "via": rel}
                    frontier.append((nxt, h + 1))
        return list(out.values())

    async def set_status(self, space, item_id, status, by=None):
        from .memory import STORE  # noqa: PLC0415  the local items live in the store's process memory
        self.status.setdefault(space, {})[item_id] = {"status": status, "superseded_by": by}
        return STORE.set_local_status(space, item_id, status, by)

    async def inactive(self, space):
        return {i for i, s in self.status.get(space, {}).items() if s["status"] != "active"}

    async def forget(self, space, ids):
        ids = set(ids)
        for key in [k for k in self.vec.get(space, {}) if k[0] in ids]:
            del self.vec[space][key]
        for gid in [g for g, e in self.edg.get(space, {}).items() if e["item_id"] in ids or e["src"] in ids
                    or e["dst"] in ids]:
            del self.edg[space][gid]
        for i in ids:
            self.status.get(space, {}).pop(i, None)

    async def drop_text_edges(self, space, ids):
        """The edges items derived from their text (not their supersedes/conflicts_with history)."""
        ids = set(ids)
        for gid in [g for g, e in self.edg.get(space, {}).items()
                    if e.get("item_id") in ids and e["rel"] not in LIFECYCLE_RELS]:
            del self.edg[space][gid]

    async def clear(self, space):
        for d in (self.vec, self.ent, self.edg, self.status):
            d.pop(space, None)


class PostgrestBackend:
    """public.memory_vectors / memory_entities / memory_edges and the two functions of migration 004."""
    name = "postgres"
    durable = True

    def _h(self, **extra):
        return {"apikey": sb.KEY, "Authorization": f"Bearer {sb.KEY}", "Content-Type": "application/json", **extra}

    def _u(self, path):
        return f"{sb.URL}/rest/v1/{path}"

    async def _req(self, method, path, ok=(200, 201, 204), **kw):
        try:
            async with egress.infra_client(timeout=15) as c:
                r = await c.request(method, self._u(path), **kw)
        except httpx.HTTPError as e:
            raise Unavailable(f"{type(e).__name__}") from e
        if r.status_code not in ok:
            raise Unavailable(f"{method} {path.split('?')[0]}: {r.status_code} {r.text[:200]}")
        return r

    async def probe(self) -> tuple[bool, str]:
        try:
            async with egress.infra_client(timeout=8) as c:
                r = await c.get(self._u("memory_vectors"), headers=self._h(), params={"limit": "0"})
                if r.status_code == 200:
                    r2 = await c.get(self._u("memories"), headers=self._h(), params={"limit": "0", "select": "status"})
                    if r2.status_code == 200:
                        return True, ""
                    r = r2
        except httpx.HTTPError as e:
            return False, f"database unreachable: {type(e).__name__}"
        if r.status_code in (400, 404) and ("does not exist" in r.text or "PGRST205" in r.text or "PGRST204" in r.text
                                            or "schema cache" in r.text):
            return False, "migration_004_not_applied"
        return False, f"probe failed: {r.status_code} {r.text[:120]}"

    async def vector_shas(self, space, model, ids):
        out = {}
        for k in range(0, len(ids), 100):
            part = ids[k:k + 100]
            r = await self._req("GET", "memory_vectors", headers=self._h(), params={
                "space": f"eq.{space}", "model": f"eq.{model}", "item_id": f"in.({','.join(part)})",
                "select": "item_id,content_sha"})
            out.update({x["item_id"]: x["content_sha"] for x in r.json()})
        return out

    async def put_vectors(self, space, rows):
        if rows:
            body = [{**r, "space": space, "embedding": json.dumps([round(x, 6) for x in r["embedding"]])} for r in rows]
            await self._req("POST", "memory_vectors?on_conflict=item_id,model", json=body,
                            headers=self._h(Prefer="resolution=merge-duplicates,return=minimal"))

    async def match(self, space, model, q, k):
        r = await self._req("POST", "rpc/agos_memory_match", headers=self._h(), json={
            "p_space": space, "p_model": model, "p_query": json.dumps([round(x, 6) for x in q]), "p_k": k})
        return [(x["item_id"], float(x["score"])) for x in r.json()]

    async def put_entities(self, space, ents):
        if ents:
            await self._req("POST", "memory_entities?on_conflict=id", json=[{**e, "space": space} for e in ents],
                            headers=self._h(Prefer="resolution=ignore-duplicates,return=minimal"))

    async def entities(self, space):
        r = await self._req("GET", "memory_entities", headers=self._h(), params={
            "space": f"eq.{space}", "select": "id,type,name,norm", "limit": "5000"})
        return r.json()

    async def put_edges(self, space, edges):
        if edges:
            await self._req("POST", "memory_edges?on_conflict=id", json=[{**e, "space": space} for e in edges],
                            headers=self._h(Prefer="resolution=ignore-duplicates,return=minimal"))

    async def edges(self, space, limit=1000):
        r = await self._req("GET", "memory_edges", headers=self._h(), params={
            "space": f"eq.{space}", "select": "id,src,src_kind,rel,dst,dst_kind,item_id,run_id,confidence,status",
            "order": "created_at.desc", "limit": str(limit)})
        return r.json()

    async def neighbors(self, space, seeds, depth):
        if not seeds:
            return []
        r = await self._req("POST", "rpc/agos_memory_neighbors", headers=self._h(),
                            json={"p_space": space, "p_seeds": list(seeds), "p_depth": depth})
        return r.json()

    async def set_status(self, space, item_id, status, by=None):
        r = await self._req("PATCH", "memories", headers=self._h(Prefer="return=representation"),
                            params={"space": f"eq.{space}", "id": f"eq.{item_id}"},
                            json={"status": status, "superseded_by": by,
                                  "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        return bool(r.json())

    async def inactive(self, space):
        return set()  # the store filters inactive items itself (memories.status), see memory.MemoryStore.list

    async def forget(self, space, ids):
        """Vectors and the edges an item asserted go by `on delete cascade`; edges that only point at it (another
        item's supersedes/conflicts_with) are removed here."""
        ids = [i for i in ids if re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", i)]
        if ids:
            lst = ",".join(ids)
            await self._req("DELETE", "memory_edges", headers=self._h(),
                            params={"space": f"eq.{space}", "or": f"(src.in.({lst}),dst.in.({lst}))"})

    async def drop_text_edges(self, space, ids):
        ids = [i for i in ids if re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", i)]
        if ids:
            await self._req("DELETE", "memory_edges", headers=self._h(),
                            params={"space": f"eq.{space}", "item_id": f"in.({','.join(ids)})",
                                    "rel": f"not.in.({','.join(LIFECYCLE_RELS)})"})

    async def clear(self, space):
        for t in ("memory_edges", "memory_entities", "memory_vectors"):
            await self._req("DELETE", t, headers=self._h(), params={"space": f"eq.{space}"})


# ============================================================ the layer
class Hybrid:
    PROBE_TTL = 60.0

    def __init__(self):
        self._local = LocalBackend()
        self._pg = PostgrestBackend()
        self._probe = {"at": 0.0, "ok": False, "reason": "not checked"}
        self.stats = {"indexed": 0, "backfilled": 0, "recalls": 0, "vector_hits": 0, "graph_hits": 0, "conflicts": 0,
                      "errors": 0, "last_error": ""}

    def backend(self):
        return self._pg if sb.enabled() else self._local

    async def ready(self):
        """The backend if usable now, else None (the reason is in status())."""
        b = self.backend()
        if b is self._local:
            return b
        now = time.time()
        if now - self._probe["at"] > self.PROBE_TTL:
            ok, why = await b.probe()
            self._probe.update(at=now, ok=ok, reason=why)
        return b if self._probe["ok"] else None

    def _err(self, e: Exception):
        self.stats["errors"] += 1
        self.stats["last_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        self._probe["at"] = 0.0  # re-probe on the next call

    def status(self) -> dict:
        e = loaded_embedder()  # never loads the model: status answers at once
        b = self.backend()
        on = b is self._local or self._probe["ok"]
        return {"backend": (b.name if on else "off"), "durable": bool(on and b.durable),
                "reason": "" if on else self._probe["reason"], "graph": on, "vector": bool(on and e),
                "embedder": e.name if e else None, "embedder_note": _EMB["reason"] if _EMB["tried"] else "not loaded yet (loads in the background at startup or on first use)", "dim": DIM, **self.stats}

    # ---------------------------------------------------------------- write path
    async def index(self, space: str, items: list[dict], hints: dict | None = None, edited: bool = False) -> dict:
        """Embed and link new or edited items. hints: {item_id: {"entities": [...], "relations": [...]}}.
        edited: the items' text changed: the links their old text asserted are removed before the new ones are
        written, so graph recall never reaches an edited item through what it no longer says (history edges stay).
        Never raises: memory indexing must not break a run; failures are counted and shown in /health."""
        b = await self.ready()
        items = [i for i in items if i.get("id") and i.get("kind") != "note"]
        if b is None or not items:
            return {"indexed": 0}
        try:
            await self._vectors(b, space, items)
            known = await b.entities(space)
            from .memory import CONFIDENCE, normalise  # noqa: PLC0415  (memory imports this module)
            all_ents, all_edges = [], []
            for it in items:
                it = normalise(dict(it))
                ents, edges = extract_graph(space, it, known, (hints or {}).get(it["id"]), CONFIDENCE[it["nature"]])
                all_ents += ents
                all_edges += edges
                known += [e for e in ents if e not in known]
            await b.put_entities(space, list({e["id"]: e for e in all_ents}.values()))
            if edited:
                await b.drop_text_edges(space, [it["id"] for it in items])
            await b.put_edges(space, list({e["id"]: e for e in all_edges}.values()))
            self.stats["indexed"] += len(items)
        except Exception as e:  # noqa: BLE001
            self._err(e)
            return {"indexed": 0, "error": self.stats["last_error"],
                    "verified": {"ok": False, "reason": self.stats["last_error"], "items": len(items)}}
        ver = await self.verify(space, items, {e["id"] for e in all_ents}, {e["id"] for e in all_edges})
        return {"indexed": len(items), "entities": len(all_ents), "edges": len(all_edges), "verified": ver}

    async def _vectors(self, b, space, items) -> int:
        e = await embedder_async()
        if e is None:
            return 0
        have = await b.vector_shas(space, e.name, [i["id"] for i in items])
        todo = [i for i in items if have.get(i["id"]) != _sha(item_text(i))]
        if not todo:
            return 0
        vecs = await embed([item_text(i) for i in todo])
        await b.put_vectors(space, [{"item_id": i["id"], "model": e.name, "embedding": v, "content_sha": _sha(item_text(i))}
                                    for i, v in zip(todo, vecs)])
        return len(todo)

    async def verify(self, space: str, items: list[dict], want_entities: set | None = None,
                     want_edges: set | None = None) -> dict:
        """Read back what index() wrote: every item has a vector of its current text (when an embedder is on) and
        every item-asserted edge points at a stored entity or item. {"ok", "items", "vectors", "missing", "dangling"}.
        A save is reported as indexed only when this holds; otherwise /health and the run show it and the next
        recall or `backfill` repairs it (index() is idempotent: same ids, upserts)."""
        items = [i for i in items if i.get("id") and i.get("kind") != "note"]
        b = await self.ready()
        if b is None:
            return {"ok": False, "reason": self._probe["reason"], "items": len(items)}
        try:
            e = await embedder_async()
            missing = []
            if e is not None and items:
                have = await b.vector_shas(space, e.name, [i["id"] for i in items])
                missing = [i["id"] for i in items if have.get(i["id"]) != _sha(item_text(i))]
            ids = {i["id"] for i in items}
            ents = {x["id"] for x in await b.entities(space)}
            edges = await b.edges(space, 5000)
            dangling = [x["id"] for x in edges if x.get("item_id") in ids and any(
                kind == "entity" and node not in ents
                for node, kind in ((x["src"], x["src_kind"]), (x["dst"], x["dst_kind"])))]
            have_edges = {x["id"] for x in edges}
            missing += [f"entity:{x}" for x in sorted((want_entities or set()) - ents)]
            missing += [f"edge:{x}" for x in sorted((want_edges or set()) - have_edges)]
        except Exception as ex:  # noqa: BLE001
            self._err(ex)
            return {"ok": False, "reason": self.stats["last_error"], "items": len(items)}
        return {"ok": not missing and not dangling, "items": len(items), "vectors": len(items) - len(missing),
                "missing": missing[:20], "dangling": dangling[:20]}

    async def supersede(self, space: str, old_ids: list[str], new_id: str | None) -> bool:
        """Keep superseded items (status + an edge to the replacement). False: lifecycle unavailable, the caller
        deletes instead (the behaviour before migration 004)."""
        b = await self.ready()
        if b is None or not old_ids:
            return False
        try:
            for old in old_ids:
                await b.set_status(space, old, "superseded", new_id)
            if new_id:
                await b.put_edges(space, [{"id": edge_id(space, new_id, "supersedes", o), "space": space, "src": new_id,
                                           "src_kind": "item", "rel": "supersedes", "dst": o, "dst_kind": "item",
                                           "item_id": new_id, "run_id": None, "confidence": 1.0, "status": "active"}
                                          for o in old_ids])
            return True
        except Exception as e:  # noqa: BLE001
            self._err(e)
            return False

    async def conflicts(self, space: str, new: list[dict], existing: list[dict]) -> list[dict]:
        """New items that likely contradict an active one: same subject and kind, very close meaning, different
        numbers. Recorded as conflicts_with edges and returned; nothing is overwritten."""
        b = await self.ready()
        e = await embedder_async()
        cands = [n for n in new if n.get("kind") not in ("task", "note") and numbers(n.get("content"))]
        if b is None or e is None or not cands:
            return []
        from .memory import subject_key  # noqa: PLC0415
        pool = [x for x in existing if x.get("kind") not in ("task", "note") and numbers(x.get("content"))]
        if not pool:
            return []
        try:
            vecs = await embed([item_text(x) for x in cands + pool])
        except Exception as ex:  # noqa: BLE001
            self._err(ex)
            return []
        nv, pv = vecs[:len(cands)], vecs[len(cands):]
        out = []
        for n, v in zip(cands, nv):
            for o, w in zip(pool, pv):
                if (o["kind"] != n["kind"] or subject_key(o.get("subject")) != subject_key(n.get("subject"))
                        or numbers(o["content"]) == numbers(n["content"])):
                    continue
                s = cosine(v, w)
                if s >= CONFLICT_MIN.get(e.name, 0.8):
                    out.append({"new": n["id"], "old": o["id"], "similarity": round(s, 3),
                                "new_content": n["content"][:200], "old_content": o["content"][:200]})
        if out:
            try:
                await b.put_edges(space, [{"id": edge_id(space, c["new"], "conflicts_with", c["old"]), "space": space,
                                           "src": c["new"], "src_kind": "item", "rel": "conflicts_with", "dst": c["old"],
                                           "dst_kind": "item", "item_id": c["new"], "run_id": None,
                                           "confidence": c["similarity"], "status": "active"} for c in out])
            except Exception as ex:  # noqa: BLE001
                self._err(ex)
            self.stats["conflicts"] += len(out)
        return out

    async def forget(self, space: str, ids: list[str]):
        b = await self.ready()
        if b is not None:
            try:
                await b.forget(space, ids)
            except Exception as e:  # noqa: BLE001
                self._err(e)

    async def clear(self, space: str):
        b = await self.ready()
        if b is not None:
            await b.clear(space)

    # ---------------------------------------------------------------- read path
    async def signals(self, space: str, goal: str, items: list[dict]) -> dict:
        """Per item id: {"vector": cosine} and/or {"graph": {"hops", "via", "entity"}}, plus "_conflicts" (pairs among
        the items) and "_meta". Also embeds up to BACKFILL_BATCH items that have no vector yet (older items)."""
        b = await self.ready()
        if b is None or not items:
            return {}
        self.stats["recalls"] += 1
        out: dict = {}
        ids = {i["id"] for i in items}
        meta = {"vector": 0, "graph": 0, "seeds": []}
        try:
            e = await embedder_async()
            if e is not None:
                missing = [i for i in items if i.get("kind") != "note"][:BACKFILL_BATCH * 4]
                n = await self._vectors(b, space, missing[:BACKFILL_BATCH]) if missing else 0
                self.stats["backfilled"] += n
                [q] = await embed([goal])
                for iid, score in await b.match(space, e.name, q, VECTOR_K):
                    if iid in ids and score >= RECALL_MIN.get(e.name, 0.4):
                        out.setdefault(iid, {})["vector"] = round(score, 4)
                        meta["vector"] += 1
            known = await b.entities(space)
            seeds = goal_seeds(goal, known)
            meta["seeds"] = list(dict.fromkeys(s["name"] for s in seeds))[:10]
            if seeds:
                names = {s["id"]: s["name"] for s in seeds}
                for nb in await b.neighbors(space, list(names), GRAPH_DEPTH):
                    if nb["kind"] == "item" and nb["node"] in ids:
                        g = out.setdefault(nb["node"], {})
                        if "graph" not in g or nb["hops"] < g["graph"]["hops"]:
                            g["graph"] = {"hops": nb["hops"], "via": nb["via"], "seeds": list(dict.fromkeys(names.values()))[:3]}
                            meta["graph"] += 1
            out["_conflicts"] = [x for x in await b.edges(space, 2000)
                                 if x["rel"] == "conflicts_with" and x["src"] in ids and x["dst"] in ids]
        except Exception as ex:  # noqa: BLE001  lexical recall still works
            self._err(ex)
            meta["error"] = self.stats["last_error"]
        self.stats["vector_hits"] += meta["vector"]
        self.stats["graph_hits"] += meta["graph"]
        out["_meta"] = meta
        return out

    async def graph(self, space: str, limit: int = 500) -> dict:
        b = await self.ready()
        if b is None:
            return {"available": False, "reason": self._probe["reason"], "entities": [], "edges": []}
        ents = await b.entities(space)
        return {"available": True, "entities": ents[:limit], "edges": await b.edges(space, limit)}


HYBRID = Hybrid()


async def backfill(space: str | None = None) -> dict:
    """Index every active item of one space (or of every space): `python -m app.memory_hybrid backfill`."""
    from .memory import STORE  # noqa: PLC0415
    if not sb.enabled():
        return {"error": "no database configured"}
    if await HYBRID.ready() is None:
        return {"error": HYBRID.status()["reason"]}
    async with egress.infra_client(timeout=30) as c:
        r = await c.get(f"{sb.URL}/rest/v1/memories", headers=HYBRID._pg._h(),
                        params={"select": "space", "status": "eq.active", "limit": "100000"})
    spaces = sorted({x["space"] for x in r.json()}) if space is None else [space]
    done = {}
    for sp in spaces:
        items = await STORE.list_hashed(sp)
        res = {"indexed": 0}
        res["before"] = await HYBRID.verify(sp, items)
        for k in range(0, len(items), BACKFILL_BATCH):
            part = await HYBRID.index(sp, items[k:k + BACKFILL_BATCH])
            res["indexed"] += part.get("indexed", 0)
        res["after"] = await HYBRID.verify(sp, items)
        done[sp[:12]] = res
    return {"spaces": len(spaces), "result": done, "status": HYBRID.status()}


if __name__ == "__main__":  # pragma: no cover
    import sys
    if sys.argv[1:2] == ["backfill"]:
        print(json.dumps(asyncio.run(backfill()), ensure_ascii=False, indent=1))
    elif sys.argv[1:2] == ["status"]:
        async def _s():
            await HYBRID.ready()
            return HYBRID.status()
        print(json.dumps(asyncio.run(_s()), ensure_ascii=False, indent=1))
    else:
        print("usage: python -m app.memory_hybrid backfill|status", file=sys.stderr)
        sys.exit(2)
