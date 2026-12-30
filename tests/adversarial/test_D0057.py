"""D-0057: count_call cleared the whole per-run call table once it held 50,000 keys, so every run still working had
its per-run tool limits reset at that moment (a tool limited to 3 calls a run could run 3 more times)."""
from app import tool_contract as tc


def test_a_live_run_keeps_its_count_when_the_table_overflows():
    tc.reset_counts()
    try:
        for _ in range(3):
            tc.count_call("live-run", "web_search")
        for i in range(50_100):  # other runs fill the table past its 50,000-key cap
            tc.count_call(f"other-{i}", "web_search")
            if i % 5000 == 0:
                tc.count_call("live-run", "fetch_url")  # the live run is still active
        assert tc.count_call("live-run", "web_search") == 4
    finally:
        tc.reset_counts()


def test_the_table_stays_bounded():
    tc.reset_counts()
    try:
        for i in range(60_000):
            tc.count_call(f"r-{i}", "t")
        assert len(tc._CALLS) <= 50_000
        assert tc.count_call("r-59999", "t") == 2  # the newest run is kept
    finally:
        tc.reset_counts()
