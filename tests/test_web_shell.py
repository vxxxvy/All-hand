"""Static checks for the web shell: every id app.js binds exists once, and no native dialogs remain."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def _ids():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    return html, re.findall(r'\bid="([^"]+)"', html)


def test_ids_unique():
    _, ids = _ids()
    dup = {i for i in ids if ids.count(i) > 1}
    assert not dup, dup


def test_every_bound_id_exists():
    html, ids = _ids()
    js = (WEB / "app.js").read_text(encoding="utf-8") + (WEB / "shell.js").read_text(encoding="utf-8")
    # ids created dynamically by app.js itself
    dynamic = {"bannerSettings", "resumeBtn", "rerunBtn"}
    used = set(re.findall(r'[$q]\("#([A-Za-z][\w-]*)', js))
    missing = sorted(used - set(ids) - dynamic)
    assert not missing, missing


def test_no_native_dialogs():
    js = (WEB / "app.js").read_text(encoding="utf-8") + (WEB / "shell.js").read_text(encoding="utf-8")
    code = "\n".join(l for l in js.splitlines() if not l.strip().startswith("//"))
    assert not re.search(r'(?<![\w.])(confirm|prompt|alert)\(', code)


def test_shell_loaded_and_mobile_ready():
    html, _ = _ids()
    assert "/static/shell.js" in html and "viewport-fit=cover" in html
    for needle in ('class="tabbar', 'id="palette"', 'id="memSheet"', 'data-stab="owner"', 'data-otab="telegram"'):
        assert needle in html, needle


def test_v4_build_present_and_served():
    """The React interface is committed as built files so the server image needs no node."""
    html = (WEB / "v4" / "index.html").read_text(encoding="utf-8")
    assert 'lang="ar"' in html and 'dir="rtl"' in html and "All-hand AGOS" in html
    for ref in re.findall(r'(?:src|href)="(/static/v4/[^"]+)"', html):
        assert (WEB / ref.removeprefix("/static/")).exists(), ref
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    assert "/static/v4/assets/" in c.get("/").text
    assert c.get("/classic").status_code == 200 and 'id="' in c.get("/classic").text
