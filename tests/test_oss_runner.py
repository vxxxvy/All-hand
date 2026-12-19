"""app/oss_runner.py: admitted tasks only, every command confined, egress only while needed, every step receipted.

The real thing (namespace, nftables, proxy, a real mirror of a public repository as uid 65534) is proven in
tests/test_oss_runner_netns.py, in the CI job `egress-netns`. These tests pin the contract around it.
"""
import contextlib
import json
import subprocess

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import oss_controller as oc
from app import oss_runner as orun
from app.oss_nonces import SqliteNonceStore
from app.receipts import Ledger

NOW = 1_800_000_000
IMG = "agos-oss-worker:1@sha256:" + "5" * 64
LIM = {"cpus": 2, "memory_mb": 2048, "pids": 256, "disk_mb": 4096, "wall_seconds": 900}


class Fake:
    def __init__(self, rc=None, verify=None):
        self.calls, self.proxy_open, self.proxies = [], False, []
        self.rc = rc or {}
        self.verify = verify if verify is not None else {"matches": True, "gaps": []}

    reaped = None

    def reap(self, unit):
        self.reaped = (self.reaped or []) + [unit]

    def execute(self, argv, timeout):
        step = argv[argv.index("-S") + 2]
        self.calls.append({"argv": argv, "timeout": timeout, "step": step, "proxy_open": self.proxy_open})
        out = {"mirror": {"digest": "d" * 64, "head": "h" * 40, "gaps": []}, "verify": self.verify,
               "restore": {"ok": True}}[step]
        return subprocess.CompletedProcess(argv, self.rc.get(step, 0), json.dumps(out) + "\n", "")

    @contextlib.contextmanager
    def proxy(self, hosts, log):
        self.proxies.append(list(hosts))
        self.proxy_open = True
        log.write_text('{"decision":"allow"}\n')
        try:
            yield
        finally:
            self.proxy_open = False


def make(tmp_path, ready=False, egress="netns-proxy", fake=None, cgroup=False):
    key = Ed25519PrivateKey.generate()
    ctl = oc.Controller(key, clock=lambda: NOW)
    w = oc.Worker(key.public_key(), egress=egress, ledger=Ledger("r"), clock=lambda: NOW, ready=lambda: ready,
                  nonces=SqliteNonceStore(tmp_path / "nonces.db", clock=lambda: NOW))
    fake = fake or Fake()
    r = orun.Runner(w, tmp_path / "state", execute=fake.execute, proxy=fake.proxy, chown=False, cgroup=cgroup,
                    reap=fake.reap)
    return ctl, r, fake


def issue(ctl, n=1, **kw):
    a = dict(task_id=f"t{n}", mode="mirror", source="https://github.com/octocat/Hello-World.git", image=IMG,
             allow_hosts=["github.com", "codeload.github.com"], limits=dict(LIM), nonce=f"nonce-{n:016d}")
    a.update(kw)
    return ctl.issue(**a)


def tools(r):
    return [x["tool"] for x in r.ledger.all()]


def test_mirror_runs_confined_with_egress_only_for_the_network_step(tmp_path):
    ctl, r, f = make(tmp_path)
    res = r.run(issue(ctl))
    assert res["ok"] and res["bundle_digest"] == "d" * 64
    assert [c["step"] for c in f.calls] == ["mirror", "verify"]
    assert [c["proxy_open"] for c in f.calls] == [True, False]  # verify runs with no way out at all
    assert f.proxies == [["codeload.github.com", "github.com"]]  # exactly the signed allowlist
    assert tools(r) == ["oss_worker.admit", "oss_runner.start", "oss_runner.mirror", "oss_runner.verify",
                        "oss_runner.end"]
    assert r.ledger.all()[-1]["ok"] and r.ledger.verify() == (True, None)


def test_every_command_is_wrapped_by_namespace_rlimits_and_unprivileged_identity(tmp_path):
    ctl, r, f = make(tmp_path)
    r.run(issue(ctl))
    for c in f.calls:
        a = c["argv"]
        assert a[:4] == ["ip", "netns", "exec", orun.NS]  # no cgroup on this host: nothing in front
        assert "--as=%d" % (2048 * 1024 * 1024) in a and "--nproc=256" in a and "--core=0" in a
        assert "--fsize=%d" % (4096 * 1024 * 1024) in a
        i = a.index("setpriv")
        assert a[i:i + 8] == orun.UNPRIV
        assert a.index("prlimit") < i < a.index("env") and a[a.index("env") + 1] == "-i"
        assert c["timeout"] <= 900


def test_mirror_goes_through_the_proxy_address(tmp_path):
    ctl, r, f = make(tmp_path)
    r.run(issue(ctl))
    m = f.calls[0]["argv"]
    assert m[m.index("--proxy") + 1] == f"http://{orun.PROXY_HOST}:{orun.PROXY_PORT}"
    assert "--allow-file" not in m


def test_sandbox_runs_a_root_owned_copy_of_the_tool(tmp_path):
    ctl, r, f = make(tmp_path)
    r.run(issue(ctl))
    tool = tmp_path / "state" / "tool" / "oss_mirror.py"
    assert tool.read_bytes() == (orun.ROOT / "app" / "oss_mirror.py").read_bytes()
    assert oct(tool.stat().st_mode & 0o777) == "0o644"
    assert str(tool) in f.calls[0]["argv"]


def test_dry_run_executes_nothing_and_receipts_the_plan(tmp_path):
    ctl, r, f = make(tmp_path, egress="dns-check-only")
    res = r.run(issue(ctl, mode="dry-run"))
    assert res["result"] == "planned" and f.calls == [] and f.proxies == []
    rec = r.ledger.all()[-1]
    assert rec["tool"] == "oss_runner.dry_run" and rec["ok"]
    assert not (tmp_path / "state").exists()


def test_refused_task_runs_nothing(tmp_path):
    ctl, r, f = make(tmp_path)
    env = issue(ctl)
    env["task"]["source"] = "https://evil.example/x.git"
    with pytest.raises(oc.TaskRefused):
        r.run(env)
    assert f.calls == [] and tools(r) == ["oss_worker.admit"]


def test_replay_runs_nothing_the_second_time(tmp_path):
    ctl, r, f = make(tmp_path)
    env = issue(ctl)
    r.run(env)
    n = len(f.calls)
    with pytest.raises(oc.TaskRefused) as e:
        r.run(env)
    assert e.value.reason == "replay" and len(f.calls) == n


def test_import_is_closed_until_the_environment_is_ready(tmp_path):
    ctl, r, f = make(tmp_path, ready=False)
    with pytest.raises(oc.TaskRefused) as e:
        r.run(issue(ctl, mode="import"))
    assert e.value.reason == "environment-not-ready" and f.calls == []


def test_import_when_ready_restores_without_network(tmp_path):
    ctl, r, f = make(tmp_path, ready=True)
    r.run(issue(ctl, mode="import"))
    assert [(c["step"], c["proxy_open"]) for c in f.calls] == [("mirror", True), ("verify", False),
                                                               ("restore", False)]


@pytest.mark.parametrize("fake,why", [(Fake(rc={"mirror": 1}), "mirror failed"),
                                      (Fake(verify={"matches": False, "gaps": []}), "verification"),
                                      (Fake(verify={"matches": True, "gaps": ["lfs"]}), "verification")])
def test_failures_are_receipted_and_raised(tmp_path, fake, why):
    ctl, r, f = make(tmp_path, fake=fake)
    with pytest.raises(orun.RunFailed) as e:
        r.run(issue(ctl))
    assert why in str(e.value)
    end = r.ledger.all()[-1]
    assert end["tool"] == "oss_runner.end" and not end["ok"]
    assert end["facts"]["proxy_log_sha256"]
    assert f.proxy_open is False  # the proxy never outlives the step


def test_bad_task_id_cannot_escape_the_state_dir(tmp_path):
    ctl, r, f = make(tmp_path)
    with pytest.raises(orun.RunFailed):
        r.run(issue(ctl, task_id="../../etc"))
    assert f.calls == [] and not r.ledger.all()[-1]["ok"]


def test_a_task_directory_is_never_reused(tmp_path):
    ctl, r, f = make(tmp_path)
    r.run(issue(ctl, n=1))
    with pytest.raises(orun.RunFailed):
        r.run(issue(ctl, n=2, task_id="t1"))


def test_wall_clock_deadline_kills_the_process_group():
    cp = orun.run_confined(["sh", "-c", "sleep 30 & sleep 30; echo never"], timeout=1)
    assert cp.returncode == -9 and "never" not in cp.stdout


def test_cli_refuses_to_start_without_the_namespace(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(orun, "netns_present", lambda ns=orun.NS: False)
    assert orun.main([str(tmp_path / "e.json"), "--controller-pub", "x", "--state", str(tmp_path)]) == 3


def test_mirror_policy_with_proxy_routes_git_through_it_and_leaves_vetting_to_it(monkeypatch):
    from app import oss_mirror as om
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw["env"]
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(om.subprocess, "run", fake_run)
    monkeypatch.setattr(om.socket, "getaddrinfo", lambda *a, **k: pytest.fail("no local DNS in the namespace"))
    pol = om.Policy(proxy="http://10.203.0.1:3128")
    assert om.check_destination("https://github.com/x/y.git", pol) == []
    om._git(["ls-remote", "https://github.com/x/y.git"], policy=pol)
    assert "http.proxy=http://10.203.0.1:3128" in seen["argv"]
    assert seen["env"]["HTTPS_PROXY"] == "http://10.203.0.1:3128" and "NO_PROXY" not in seen["env"]


def test_mirror_cli_accepts_only_a_numeric_proxy_address(capsys):
    from app import oss_mirror as om
    assert om.main(["mirror", "https://github.com/x/y.git", "b", "--proxy", "http://evil.example:3128"]) == 2


def test_with_cgroups_every_step_has_its_own_scope_and_is_reaped(tmp_path):
    ctl, r, f = make(tmp_path, cgroup=True)
    r.run(issue(ctl))
    for c, step in zip(f.calls, ("mirror", "verify")):
        a = c["argv"]
        assert a[:5] == ["systemd-run", "--scope", "--quiet", "--collect", f"--unit=agos-oss-t1-{step}"]
        props = [a[i + 1] for i, x in enumerate(a) if x == "-p"]
        assert props == ["CPUQuota=200%", "MemoryMax=2048M", "MemorySwapMax=0", "TasksMax=256"]
        assert a[a.index("--") + 1:a.index("--") + 5] == ["ip", "netns", "exec", orun.NS]
    assert f.reaped == ["agos-oss-t1-mirror", "agos-oss-t1-verify"]
    start = next(x for x in r.ledger.all() if x["tool"] == "oss_runner.start")
    assert "cpus" in start["facts"]["enforced"] and start["facts"]["not_enforced"] == []


def test_without_cgroups_the_receipt_says_cpus_is_not_enforced(tmp_path):
    ctl, r, f = make(tmp_path, cgroup=False)
    r.run(issue(ctl))
    start = next(x for x in r.ledger.all() if x["tool"] == "oss_runner.start")
    assert start["facts"]["not_enforced"] == ["cpus"] and start["facts"]["cgroup"] is None


def test_the_scope_is_reaped_even_when_the_step_fails(tmp_path):
    ctl, r, f = make(tmp_path, cgroup=True, fake=Fake(rc={"mirror": 1}))
    with pytest.raises(orun.RunFailed):
        r.run(issue(ctl))
    assert f.reaped == ["agos-oss-t1-mirror"]


def test_unit_names_are_checked():
    with pytest.raises(orun.RunFailed):
        orun.cgroup_prefix(LIM, "agos-oss-x;rm -rf /")


def test_cli_refuses_without_cgroups_unless_told(tmp_path, monkeypatch):
    monkeypatch.setattr(orun, "netns_present", lambda ns=orun.NS: True)
    monkeypatch.setattr(orun, "cgroup_available", lambda: False)
    assert orun.main([str(tmp_path / "e.json"), "--controller-pub", "x", "--state", str(tmp_path)]) == 3


def test_reap_targets_the_scope_unit_not_a_service(monkeypatch):
    calls = []
    monkeypatch.setattr(orun.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    orun.reap_unit("agos-oss-t1-mirror")
    assert calls == [["systemctl", "kill", "--signal=SIGKILL", "agos-oss-t1-mirror.scope"],
                     ["systemctl", "stop", "agos-oss-t1-mirror.scope"]]
    orun.reap_unit(None)
    assert len(calls) == 2


# ---- per-task disk: the work directory is its own filesystem ---------------------------------------------------

def test_the_task_gets_its_own_filesystem_before_anything_runs(tmp_path):
    ctl, r, f = make(tmp_path)
    seen = []
    r.quota = lambda work, mb: seen.append((work.name, mb, len(f.calls))) or "loop-ext4"
    r.run(issue(ctl))
    assert seen == [("t1", 4096, 0)]
    start = next(x for x in r.ledger.all() if x["tool"] == "oss_runner.start")
    assert start["facts"]["disk"] == "per-task loop-ext4"


def test_without_a_quota_the_receipt_says_disk_is_per_file(tmp_path):
    ctl, r, f = make(tmp_path)
    r.run(issue(ctl))
    start = next(x for x in r.ledger.all() if x["tool"] == "oss_runner.start")
    assert start["facts"]["disk"] == "per-file only"


def test_a_failing_quota_mount_is_a_receipted_failure_and_nothing_runs(tmp_path):
    ctl, r, f = make(tmp_path)

    def boom(work, mb):
        raise orun.RunFailed("disk quota: mount failed: no loop device")
    r.quota = boom
    with pytest.raises(orun.RunFailed, match="no loop device"):
        r.run(issue(ctl))
    assert f.calls == []
    end = r.ledger.all()[-1]
    assert end["tool"] == "oss_runner.end" and not end["ok"]


def test_quota_mount_commands(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(orun.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    work = tmp_path / "t1"
    work.mkdir()
    assert orun.quota_mount(work, 64) == "loop-ext4"
    img = tmp_path / "t1.img"
    assert img.stat().st_size == 64 * 1024 * 1024 and (img.stat().st_mode & 0o777) == 0o600
    assert calls[0][:2] == ["mkfs.ext4", "-q"] and f"root_owner={orun.UNPRIV_UID}:{orun.UNPRIV_UID}" in calls[0]
    assert calls[1] == ["mount", "-o", "loop,nosuid,nodev,noexec", str(img), str(work)]
    with pytest.raises(orun.RunFailed):  # never reuse (or overwrite) an existing task image
        orun.quota_mount(work, 64)


def test_quota_mount_failure_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(orun.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 32, "", "no loop"))
    (tmp_path / "t1").mkdir()
    with pytest.raises(orun.RunFailed, match="mkfs.ext4 failed: no loop"):
        orun.quota_mount(tmp_path / "t1", 64)


def test_release_removes_image_and_directory(tmp_path, capsys):
    tasks = tmp_path / "tasks"
    (tasks / "t1").mkdir(parents=True)
    (tasks / "t1.img").write_bytes(b"x")
    assert orun.main(["release", "--state", str(tmp_path), "--task-id", "t1"]) == 0
    assert not (tasks / "t1").exists() and not (tasks / "t1.img").exists()
    assert json.loads(capsys.readouterr().out.strip())["was_mounted"] is False
    assert orun.main(["release", "--state", str(tmp_path), "--task-id", "../x"]) == 4
