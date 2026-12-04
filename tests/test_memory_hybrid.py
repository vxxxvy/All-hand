"""Hybrid memory (app/memory_hybrid.py): vector similarity + a knowledge graph, fused with lexical BM25.

Unit level, in-process backend. The real Postgres/pgvector path is tests/test_memory_hybrid_postgres.py; the real
neural model is exercised at the end of this file (skipped unless fastembed and its model are present, required in CI
with AGOS_REQUIRE_EMBED=1).
"""
import os

import pytest

from app import memory
from app import memory_hybrid as mh
from app.orchestrator import Orchestrator, Run
from tests.test_memory_provenance import FakeLLM

SPACE = "hybrid_A_0123456789abcdef"
OTHER = "hybrid_B_0123456789abcdef"


def setup_function():
    memory.STORE._mem.clear()


def _item(i, content, subject=None, kind="finding", nature="user_stated", evidence=None, run_id=None, importance=3):
    return memory.normalise({"id": i, "kind": kind, "nature": nature, "subject": subject, "content": content,
                             "evidence": evidence, "run_id": run_id, "importance": importance, "created_at": 1.0})


async def _put(space, items, hints=None):
    await memory.STORE.add(space, items)
    return await mh.HYBRID.index(memory.space_hash(space), items, hints)


async def _signals(space, goal):
    items = await memory.STORE.list(space)
    return items, await mh.HYBRID.signals(memory.space_hash(space), goal, items)


# ============================================================ graph extraction
def test_graph_extraction_is_deterministic_and_rejects_secrets_and_bad_hints():
    it = _item("i1", "مبيعات نفحة 40 ألف", subject="متجر نفحة", kind="project",
               evidence="راجع https://www.stats.gov.sa/x", run_id="r1")
    hints = {"entities": [{"name": "سلة", "type": "organization"}, {"name": "sk-abcdefghijklmnop123", "type": "topic"},
                          {"name": "x", "type": "topic"}, {"name": "غريب", "type": "weapon"}, "not a dict"],
             "relations": [{"s": "متجر نفحة", "st": "project", "r": "يبيع عبر", "o": "سلة", "ot": "organization"},
                           {"s": "a b", "r": "bad rel!!", "o": "c d"}, {"s": "password123", "r": "has", "o": "z z"}]}
    e1, g1 = mh.extract_graph("sp", it, [], hints)
    e2, g2 = mh.extract_graph("sp", it, [], hints)
    assert (e1, g1) == (e2, g2)  # same item -> same ids: re-indexing is a no-op
    names = {e["name"] for e in e1}
    assert {"متجر نفحة", "stats.gov.sa", "r1", "سلة"} <= names
    assert not any("sk-" in n or "password" in n or n == "x" or n == "غريب" for n in names)
    rels = {(g["rel"], g["src_kind"], g["dst_kind"]) for g in g1}
    assert ("about", "item", "entity") in rels and ("cites", "item", "entity") in rels
    assert ("from_run", "item", "entity") in rels and ("يبيع_عبر", "entity", "entity") in rels
    assert not any(g["rel"].startswith("bad") for g in g1)
    assert all(g["item_id"] == "i1" for g in g1)


def test_mention_linking_uses_known_entities_but_not_runs_or_sources():
    known = [{"id": "e_a", "type": "project", "name": "متجر نفحة", "norm": mh.norm_text("متجر نفحة")},
             {"id": "e_r", "type": "run", "name": "run1", "norm": "run1"},
             {"id": "e_s", "type": "source", "name": "stats.gov.sa", "norm": "stats.gov.sa"}]
    _, g = mh.extract_graph("sp", _item("i2", "زاد الطلب في متجر نفحة run1 stats.gov.sa"), known)
    assert [x["dst"] for x in g if x["rel"] == "mentions"] == ["e_a"]


# ============================================================ vector + graph recall
async def test_vector_recall_finds_a_related_item_lexical_misses_and_explains_why():
    await _put(SPACE, [_item("v1", "ميزانية حملة إعلانات التسويق 5000 ريال شهريا"),
                       _item("v2", "The office printer needs new toner")])
    goal = "كم ميزانيات الإعلان؟"
    items, sig = await _signals(SPACE, goal)
    assert "vector" in sig.get("v1", {}) and "v2" not in sig
    got = memory.recall(goal, items, signals=sig)
    [hit] = [i for i in got if i["id"] == "v1"]
    assert "vector" in hit["why"]
    assert not [i for i in got if i["id"] == "v2"]
    # (an item only the vector finds, with no lexical match at all: test_real_model_end_to_end_recall)


def test_fusion_admits_an_item_through_any_one_signal_and_ranks_agreement_first():
    items = [_item("a", "لا علاقة بالسؤال"), _item("b", "ميزانية التسويق"), _item("c", "شيء ثالث")]
    sig = {"a": {"vector": 0.6}, "b": {"vector": 0.5, "graph": {"hops": 1, "via": "about"}}}
    out = memory.fuse("ميزانية التسويق", items, sig, 10)
    assert [i["id"] for _, i in out] == ["b", "a"]  # c: no signal clears its threshold
    assert set(out[0][1]["why"]) == {"lexical", "vector", "graph"} and set(out[1][1]["why"]) == {"vector"}


def test_arabic_punctuation_is_not_part_of_a_word():
    assert mh.norm_text("ما مخاطر متجر نفحة؟ نعم، لا؛") == mh.norm_text("ما مخاطر متجر نفحة نعم لا")
    assert mh.norm_text("مُتَجر") == "متجر"
    assert memory.tokens("متجر نفحة؟") == memory.tokens("متجر نفحة")


async def test_graph_recall_reaches_an_item_two_hops_away_with_no_shared_words():
    rel = {"relations": [{"s": "متجر نفحة", "st": "project", "r": "يورد_من", "o": "مصنع الشرق", "ot": "organization"}]}
    await _put(SPACE, [_item("g1", "نفحة تشتري العبوات من مصنع الشرق", subject="متجر نفحة", kind="project")],
               {"g1": rel})
    await _put(SPACE, [_item("g2", "تأخر الشحن ثلاثة أسابيع في الربع الماضي", subject="مصنع الشرق")])
    goal = "ما مخاطر متجر نفحة؟"
    items, sig = await _signals(SPACE, goal)
    assert "متجر نفحة" in sig["_meta"]["seeds"]
    assert sig["g2"]["graph"]["hops"] == 2  # goal -> متجر نفحة -> مصنع الشرق -> g2 (item->entity edges)
    hit = {i["id"]: i for i in memory.recall(goal, items, signals=sig)}
    assert "graph" in hit["g2"]["why"]


async def test_other_projects_and_test_data_stay_out_even_when_vector_or_graph_finds_them():
    await _put(SPACE, [_item("p1", "مبيعات متجر نفحة 40 ألف ريال", subject="متجر نفحة", kind="project"),
                       _item("p2", "مبيعات مقهى الورد 90 ألف ريال", subject="مقهى الورد", kind="project"),
                       _item("p3", "مبيعات تجريبية لمتجر نفحة 999", subject="متجر نفحة", nature="scenario")])
    goal = "حلل مبيعات متجر نفحة"
    items, sig = await _signals(SPACE, goal)
    # whatever the signals find (here: forced, the strongest possible vector and graph hits) ...
    sig["p2"] = {"vector": 0.99, "graph": {"hops": 1, "via": "about"}}
    sig["p3"] = {"vector": 0.99, "graph": {"hops": 1, "via": "about"}}
    ids = {i["id"] for i in memory.recall(goal, items, signals=sig)}
    assert "p1" in ids and "p2" not in ids and "p3" not in ids  # ... another project and test data stay out
    assert "p3" in {i["id"] for i in memory.recall("سيناريو تجريبي: " + goal, items, signals=sig)}


async def test_spaces_are_isolated_for_vectors_and_graph():
    await _put(SPACE, [_item("a1", "ميزانية التسويق 5000 ريال", subject="متجر نفحة")])
    await _put(OTHER, [_item("b1", "ميزانية التسويق 7000 ريال", subject="متجر نفحة")])
    b = mh.HYBRID._local
    qa = (await mh.embed(["ميزانية التسويق"]))[0]
    assert [i for i, _ in await b.match(memory.space_hash(SPACE), mh.HASH_MODEL, qa, 10)] == ["a1"]
    ea = {e["id"] for e in await b.entities(memory.space_hash(SPACE))}
    eb = {e["id"] for e in await b.entities(memory.space_hash(OTHER))}
    assert ea and eb and not (ea & eb)  # entity ids include the space
    _, sig = await _signals(OTHER, "ميزانية التسويق في متجر نفحة")
    assert "a1" not in sig and "b1" in sig


async def test_unchanged_items_are_not_re_embedded_and_old_items_are_backfilled_on_recall():
    calls = []
    real = mh.HashEmbedder.embed

    def spy(self, texts):
        calls.append(list(texts))
        return real(self, texts)
    mp = pytest.MonkeyPatch()
    mp.setattr(mh.HashEmbedder, "embed", spy)
    try:
        await memory.STORE.add(SPACE, [_item("old", "قرار قديم بإيقاف الإعلانات المدفوعة")])  # stored before 004
        await mh.HYBRID.signals(memory.space_hash(SPACE), "الإعلانات", await memory.STORE.list(SPACE))
        assert any("قرار قديم بإيقاف الإعلانات المدفوعة" in t for c in calls for t in c)
        calls.clear()
        await mh.HYBRID.index(memory.space_hash(SPACE), await memory.STORE.list(SPACE))
        assert not [t for c in calls for t in c if "قرار قديم" in t]  # same text, same sha: no new embedding
    finally:
        mp.undo()


# ============================================================ conflicts and lifecycle
async def test_close_statement_with_different_numbers_is_recorded_as_conflict_and_shown():
    old = _item("c1", "مبيعات متجر نفحة الشهرية 40 ألف ريال", subject="متجر نفحة", kind="project")
    new = _item("c2", "مبيعات متجر نفحة الشهرية 55 ألف ريال", subject="متجر نفحة", kind="project")
    same = _item("c3", "مبيعات متجر نفحة الشهرية 40 ألف ريال حسب آخر تقرير", subject="متجر نفحة", kind="project")
    other = _item("c4", "مبيعات مقهى الورد الشهرية 55 ألف ريال", subject="مقهى الورد", kind="project")
    await _put(SPACE, [old])
    await _put(SPACE, [new, same, other])
    found = await mh.HYBRID.conflicts(memory.space_hash(SPACE), [new, same, other], [old])
    assert [(c["new"], c["old"]) for c in found] == [("c2", "c1")]  # same numbers / other subject: no conflict
    items, sig = await _signals(SPACE, "مبيعات متجر نفحة")
    assert [(c["src"], c["dst"]) for c in sig["_conflicts"]] == [("c2", "c1")]
    got = memory.recall("مبيعات متجر نفحة", items, signals=sig)
    [note] = [i for i in got if i["id"] == "_conflict"]
    assert "40 ألف" in note["content"] and "55 ألف" in note["content"]
    assert {i["id"] for i in await memory.STORE.list(SPACE)} >= {"c1", "c2"}  # nothing silently overwritten


async def test_supersede_keeps_history_hides_it_from_vector_recall_and_links_it():
    sh = memory.space_hash(SPACE)
    await _put(SPACE, [_item("s1", "ميزانية التسويق 5000 ريال"), _item("s2", "ميزانية التسويق 8000 ريال")])
    assert await mh.HYBRID.supersede(sh, ["s1"], "s2")
    assert [i["id"] for i in await memory.STORE.list(SPACE)] == ["s2"]
    raw = {i["id"]: i for i in memory.STORE._mem[sh]}
    assert raw["s1"]["status"] == "superseded" and raw["s1"]["superseded_by"] == "s2"
    q = (await mh.embed(["ميزانية التسويق"]))[0]
    assert "s1" not in {i for i, _ in await mh.HYBRID._local.match(sh, mh.HASH_MODEL, q, 10)}
    assert any(e["rel"] == "supersedes" and e["src"] == "s2" and e["dst"] == "s1"
               for e in await mh.HYBRID._local.edges(sh))


async def test_delete_and_clear_remove_vectors_and_edges():
    sh = memory.space_hash(SPACE)
    await _put(SPACE, [_item("d1", "ميزانية التسويق 5000", subject="متجر نفحة"), _item("d2", "خطة المحتوى", subject="متجر نفحة")])
    await memory.STORE.delete(SPACE, ["d1"])
    b = mh.HYBRID._local
    assert not [k for k in b.vec.get(sh, {}) if k[0] == "d1"]
    assert not [e for e in b.edg.get(sh, {}).values() if "d1" in (e["item_id"], e["src"], e["dst"])]
    assert [k for k in b.vec[sh] if k[0] == "d2"]
    await memory.STORE.clear(SPACE)
    assert sh not in b.vec and sh not in b.edg and sh not in b.ent


async def test_embedder_off_falls_back_to_lexical_and_says_so(monkeypatch):
    monkeypatch.setenv("AGOS_EMBEDDER", "off")
    mh.reset_embedder()
    await _put(SPACE, [_item("o1", "ميزانية التسويق 5000 ريال", subject="متجر نفحة")])
    items, sig = await _signals(SPACE, "ميزانية التسويق")
    assert "vector" not in sig.get("o1", {})
    st = mh.HYBRID.status()
    assert st["vector"] is False and st["graph"] is True and "disabled" in st["embedder_note"]
    assert [i["id"] for i in memory.recall("ميزانية التسويق", items, signals=sig)] == ["o1"]


async def test_backend_failure_never_breaks_a_run_and_is_visible(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(mh.HYBRID._local, "match", boom)
    monkeypatch.setattr(mh.HYBRID._local, "put_vectors", boom)
    res = await _put(SPACE, [_item("f1", "ميزانية التسويق 5000 ريال")])
    assert res["indexed"] == 0 and "db down" in res["error"]
    items, sig = await _signals(SPACE, "ميزانية التسويق")
    assert "db down" in sig["_meta"]["error"]
    assert [i["id"] for i in memory.recall("ميزانية التسويق", items, signals=sig)] == ["f1"]  # lexical still works
    assert mh.HYBRID.status()["errors"] >= 2


# ============================================================ end to end through the orchestrator
async def test_a_run_indexes_its_memory_and_the_next_run_recalls_it_with_why():
    ex = {"task_summary": "خطة تسويق", "add": [
        {"kind": "decision", "nature": "user_stated", "subject": "متجر نفحة", "evidence": "قررت ميزانية إعلانات 5000 ريال",
         "content": "ميزانية إعلانات متجر نفحة 5000 ريال شهريا", "importance": 4,
         "entities": [{"name": "سناب شات", "type": "organization"}],
         "relations": [{"s": "متجر نفحة", "st": "project", "r": "يعلن_في", "o": "سناب شات", "ot": "organization"}]}]}
    r1 = Run(goal="قررت ميزانية إعلانات 5000 ريال لمتجر نفحة", llm_public={}, memory_space=SPACE)
    await Orchestrator(r1, FakeLLM(ex)).execute()
    assert r1.memory["saved"] and r1.memory["graph"]["indexed"] >= 1
    r2 = Run(goal="ما خطة الإعلان في سناب شات؟", llm_public={}, memory_space=SPACE)
    llm = FakeLLM()
    await Orchestrator(r2, llm).execute()
    hy = r2.memory["hybrid"]
    assert hy["graph"] >= 1 or hy["vector"] >= 1
    assert "5000" in llm.planner_inputs[0]


# ============================================================ the real neural model
def _model_or_skip():
    try:
        return mh.FastEmbedder()
    except Exception as e:  # noqa: BLE001
        if os.environ.get("AGOS_REQUIRE_EMBED") == "1":
            raise
        pytest.skip(f"fastembed model unavailable: {type(e).__name__}")


def test_real_model_ranks_arabic_meaning_above_unrelated_text():
    m = _model_or_skip()
    q, budget, ads, other = m.embed(["كم ميزانية التسويق؟", "خصصنا 5000 ريال للحملات الإعلانية هذا الشهر",
                                     "تكلفة الإعلانات في سناب شات", "The printer needs toner"])
    assert len(q) == mh.DIM
    s_b, s_a, s_o = mh.cosine(q, budget), mh.cosine(q, ads), mh.cosine(q, other)
    assert s_b >= mh.RECALL_MIN[mh.FAST_MODEL] and s_a >= mh.RECALL_MIN[mh.FAST_MODEL]
    assert s_o < mh.RECALL_MIN[mh.FAST_MODEL] and min(s_b, s_a) - s_o > 0.2


async def test_real_model_end_to_end_recall(monkeypatch):
    _model_or_skip()
    monkeypatch.setenv("AGOS_EMBEDDER", "fastembed")
    mh.reset_embedder()
    await _put(SPACE, [_item("m1", "خصصنا 5000 ريال للحملات الإعلانية هذا الشهر"),
                       _item("m2", "The printer needs toner")])
    items, sig = await _signals(SPACE, "كم ميزانية التسويق؟")
    assert mh.HYBRID.status()["embedder"] == mh.FAST_MODEL
    assert not [i for s, i in memory.rank("كم ميزانية التسويق؟", items) if s > 0.5]  # no shared word at all
    assert "vector" in sig.get("m1", {}) and "m2" not in sig
    assert "m1" in {i["id"] for i in memory.recall("كم ميزانية التسويق؟", items, signals=sig)}



# ============================================================ edit: the graph follows the new text
async def test_an_edit_removes_the_links_the_old_text_asserted_and_keeps_history():
    rel = {"e1": {"relations": [{"s": "متجر نفحة", "st": "project", "r": "يورد_من", "o": "مصنع الشرق",
                                 "ot": "organization"}]}}
    await _put(SPACE, [_item("e1", "نفحة تشتري العبوات من مصنع الشرق", subject="متجر نفحة", kind="project")], rel)
    await _put(SPACE, [_item("e0", "نفحة كانت تشتري من مورد محلي", subject="متجر نفحة")])
    sh = memory.space_hash(SPACE)
    assert await mh.HYBRID.supersede(sh, ["e0"], "e1")
    b = mh.HYBRID._local
    east = mh.entity_id(sh, "organization", "مصنع الشرق")
    sha0 = (await b.vector_shas(sh, mh.HASH_MODEL, ["e1"]))["e1"]
    _, sig = await _signals(SPACE, "ما علاقة مصنع الشرق؟")
    assert sig["e1"]["graph"]["hops"] == 1  # before: reached through what the text says

    await memory.STORE.update(SPACE, "e1", {"content": "نفحة تشتري العبوات من مصنع الغرب"})
    edges = await b.edges(sh)
    assert not [e for e in edges if east in (e["src"], e["dst"])]  # the old text's links are gone ...
    assert [e for e in edges if e["rel"] == "supersedes" and e["src"] == "e1" and e["dst"] == "e0"]  # history stays
    assert [e for e in edges if e["src"] == "e1" and e["rel"] == "about"]  # the subject is still linked
    assert (await b.vector_shas(sh, mh.HASH_MODEL, ["e1"]))["e1"] != sha0  # re-embedded from the new text
    _, sig = await _signals(SPACE, "ما علاقة مصنع الشرق؟")
    assert "graph" not in sig.get("e1", {})  # ... so graph recall no longer reaches it through them


async def test_a_new_item_is_not_treated_as_an_edit():
    await _put(SPACE, [_item("n1", "مبيعات متجر نفحة 40 ألف ريال", subject="متجر نفحة")])
    sh = memory.space_hash(SPACE)
    before = {e["id"] for e in await mh.HYBRID._local.edges(sh)}
    await _put(SPACE, [_item("n2", "مبيعات مقهى الورد 90 ألف ريال", subject="مقهى الورد")])
    assert before <= {e["id"] for e in await mh.HYBRID._local.edges(sh)}
