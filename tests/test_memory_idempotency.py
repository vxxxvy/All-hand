"""Memory identity and idempotency without a database (the in-process store). The Postgres side, concurrency and
disconnects included, is in tests/test_memory_idempotency_postgres.py."""
import pytest

from app import memory, store


@pytest.fixture(autouse=True)
def local(monkeypatch):
    monkeypatch.setattr(store, "URL", "")
    monkeypatch.setattr(store, "KEY", "")
    memory.STORE._mem.clear()
    yield
    memory.STORE._mem.clear()


def _it(i, content, nature="user_stated", subject=None, kind="finding"):
    return memory.normalise({"id": i, "kind": kind, "nature": nature, "subject": subject, "content": content,
                             "evidence": None, "run_id": None, "importance": 3, "created_at": 1.0})


def test_identity_is_source_subject_and_exact_normalised_wording_not_similarity():
    base = memory.identity(_it("a", "ميزانية التسويق 5000 ريال", subject="متجر نفحة"))
    assert memory.identity(_it("b", "  ميزانيةُ التسويق 5000 ريال ", subject="متجر نفحة")) == base  # diacritics/space
    assert memory.identity(_it("c", "ميزانية التسويق 5000 ريال", nature="assumption", subject="متجر نفحة")) != base
    assert memory.identity(_it("d", "ميزانية التسويق 5000 ريال", subject="مقهى الواحة")) != base
    assert memory.identity(_it("e", "ميزانية التسويق 6000 ريال", subject="متجر نفحة")) != base  # one digit differs
    assert memory.identity(_it("f", "ميزانية الإعلانات 5000 ريال", subject="متجر نفحة")) != base  # a synonym is not


def test_stable_ids_repeat_per_run_and_differ_across_runs_and_spaces():
    k = memory.identity(_it("a", "x y z"))
    assert memory.stable_id("space_one_0123456789", "r1", k) == memory.stable_id("space_one_0123456789", "r1", k)
    assert memory.stable_id("space_one_0123456789", "r2", k) != memory.stable_id("space_one_0123456789", "r1", k)
    assert memory.stable_id("space_two_0123456789", "r1", k) != memory.stable_id("space_one_0123456789", "r1", k)


def test_dedupe_batch_keeps_the_most_trusted_and_prefers_a_fact_over_the_task_summary():
    s = _it("s", "اعتماد الخطة الأولى", nature="task_output", kind="task")
    d = _it("d", "اعتماد الخطة الأولى", nature="user_stated", kind="decision")
    o = _it("o", "شيء آخر")
    assert [i["id"] for i in memory.dedupe_batch([s, d, o])] == ["d", "o"]


async def test_local_store_add_is_idempotent_and_maps_to_the_existing_row():
    sp = "local_space_0123456789"
    got = await memory.STORE.add(sp, [_it("a", "حقيقة")])
    assert got == {"a": {"id": "a", "inserted": True}}
    assert await memory.STORE.add(sp, [_it("a", "حقيقة")]) == {"a": {"id": "a", "inserted": False}}
    assert await memory.STORE.add(sp, [_it("b", "حقيقة")]) == {"b": {"id": "a", "inserted": False}}
    assert len(await memory.STORE.list(sp)) == 1


async def test_local_edit_refuses_to_duplicate_another_active_item():
    sp = "local_space_0123456789"
    await memory.STORE.add(sp, [_it("a", "المورد الريف", nature="user_confirmed"),
                                _it("b", "المورد السهل", nature="user_confirmed")])
    with pytest.raises(memory.MemoryDuplicate):
        await memory.STORE.update(sp, "b", {"content": "المورد الريف", "nature": "user_confirmed"})
