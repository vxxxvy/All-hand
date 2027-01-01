"""D-0084 (F-10): the baseline command `pytest -q -n auto` needs pytest-xdist, which requirements-dev.txt did not
list. Location: requirements-dev.txt:2@7af4686d."""
import re
from pathlib import Path

REQ = (Path(__file__).resolve().parents[2] / "requirements-dev.txt").read_text()


def test_pytest_xdist_is_pinned():
    assert re.search(r"^pytest-xdist==\d+\.\d+(\.\d+)?\b", REQ, re.M)
