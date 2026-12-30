"""D-0044 (audit 2026-12-29, L-9): «main in All-hand is protected by the test check only, with 0 approvals». The
classic branch-protection API does show 0, but main is governed by repository ruleset 29704624 «Protect main branch»:
1 approval, code-owner review, approval of the last push, the `test` check, no bypass actors (evidence in
ledger/baseline.md, read with `gh api repos/vxxxvy/All-hand/rulesets/29704624`). The private repository has no branch
protection at all (HTTP 403 on the Free plan): its evidence is self-attested, owner task OT-11. This test pins the
part that lives in this repository: CODEOWNERS names the reviewer the ruleset requires."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_codeowners_requires_the_owner_on_everything():
    co = next(p for p in (ROOT / ".github" / "CODEOWNERS", ROOT / "CODEOWNERS") if p.exists()).read_text()
    assert any(line.split()[:1] == ["*"] and "@xuuux-voox" in line for line in co.splitlines()), co
