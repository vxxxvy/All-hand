"""Static checks for the web interface (the React build committed under web/v4)."""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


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
    assert c.get("/classic").status_code == 404  # the classic page was retired; everything lives in v4


def test_v4_owner_panel_covers_former_classic_features():
    """WhatsApp, MCP servers and the tool audit moved from the retired classic page into the owner panel."""
    import glob
    js = open(glob.glob(str(WEB / "v4" / "assets" / "index-*.js"))[0], encoding="utf-8").read()
    for path in ("/api/admin/whatsapp/request", "/api/admin/whatsapp/inbox", "/api/admin/mcp/servers",
                 "/refresh", "/api/admin/tools/audit", "/api/admin/browser-sessions"):
        assert path in js, path
    assert "/classic" not in js
