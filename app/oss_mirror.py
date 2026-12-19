"""A mirror of an upstream project that can be restored later, proven by evidence rather than by a clone exit code.

Why: `git clone` succeeds while the result is still unrestorable. A shallow clone looks complete; a mirror whose
LFS objects were never fetched opens fine today and fails the day someone restores it; a parent repo restored
without its submodule commits points at trees nobody has. Policy §4 and the PR acceptance table both say a clone
is not proof, and §6 says a level is never claimed without independent evidence — so this module produces a
mirror *bundle* and a JSON record of what it verified, and `restore()` re-derives that record offline from the
bundle alone. The digest of that record is what changes when the upstream content changes, and what stays equal
when a re-run changed nothing.

Bundle layout::

    <dest>/repo.git              bare mirror of the upstream (no shallow file, every ref)
    <dest>/submodules/<id>.git   bare mirrors of each submodule repository
    <dest>/lfs/objects/…         LFS objects, copied out of the bare repo so a restore does not depend on it
    <dest>/agos-mirror.json      the evidence of the last `mirror` run

Deliberate limits, recorded as gaps instead of being hidden: submodules nested more than one level below the
upstream are detected and reported (`nested_submodules`), never silently skipped; an LFS pointer whose object is
missing is a gap, not a warning; a mirror is never created over a directory this tool did not make.

Nothing here executes project code and nothing writes outside the bundle directory: no checkout, no hooks, no
build, and every path is confined to the work root the caller passes.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SCHEMA = "agos.mirror/1"
MARKER = "agos-mirror.json"
TOOL = "app.oss_mirror"
MAX_OBJECT_SCAN = 2_000_000  # a mirror bigger than this is not scanned pointer-by-pointer; recorded as a gap


class MirrorError(RuntimeError):
    """The operation could not be carried out. Always carries a redacted message."""


@dataclass(frozen=True)
class Policy:
    """"What the caller allows. Defaults are the narrow ones: https only, no file:// unless asked for."""
    allow_schemes: tuple[str, ...] = ("https",)
    allow_file: bool = False
    require_lfs: bool = True
    max_submodule_depth: int = 1
    timeout: int = 3600
    extra_git_config: tuple[str, ...] = field(default=())
    # An https URL is not a safe destination by itself: a project's .gitmodules can point at a loopback,
    # private, link-local or metadata address. Resolving and refusing those is the only egress rule a process
    # can enforce on itself; tests turn it off to reach their own local fixtures.
    allow_private_hosts: bool = False
    # Inside the worker namespace there is no DNS and no route except the egress proxy
    # (deploy/netns/agos-netns.sh). Then git goes through `proxy`, and the proxy is what resolves names and
    # refuses non-global addresses and hosts outside the task's allowlist (app/egress_proxy.py): the local
    # resolve-and-refuse check is replaced by that enforced one, never just dropped.
    proxy: str | None = None

    def schemes(self) -> tuple[str, ...]:
        return self.allow_schemes + (("file",) if self.allow_file else ())


# ------------------------------------------------------------------ URL handling
_USERINFO = re.compile(r"([a-z][a-z0-9+.-]*://)[^/@\s]+@")


def url_fingerprint(url: str) -> str:
    """Identity of a source URL: the sha256 of the RAW value, so two urls that differ only in a query stay apart
    without the query ever being written into the record."""
    return hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()


_SECRET_PARAM = re.compile(r"(?i)(token|access[_-]?token|key|api[_-]?key|secret|signature|sig|password|auth)=")


def redact(url: str) -> str:
    """A URL safe to write into evidence, a log or an error.

    Userinfo is dropped, and so are the query and the fragment: a token or an access key in a query string is as
    much a credential as one in the userinfo, and this tool has no reason to keep either — a git remote is
    identified by scheme, host, port and path.
    """
    u = str(url or "")
    u = _USERINFO.sub(r"\1", u)
    try:
        parts = urlsplit(u)
    except ValueError:
        return "<رابط غير صالح>"
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    kept_query = ""
    if parts.query and not _SECRET_PARAM.search(parts.query):
        kept_query = ""  # never carried: the record does not need it and cannot tell a harmless one from a secret
    return urlunsplit((parts.scheme, netloc, parts.path, kept_query, ""))


def _is_public(host: str) -> bool:
    """True only for a globally routable address. Loopback, private, link-local, reserved and metadata fail."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_global)


def check_destination(url: str, policy: Policy) -> list[str]:
    """Refuse a network destination that is not globally routable. Returns the addresses it resolved to."""
    if policy.allow_private_hosts:
        return []
    if policy.proxy:
        return []  # the egress proxy vets every destination (see Policy.proxy)
    scheme = _scheme(url)
    if scheme == "file":
        return []
    if scheme == "ssh":
        return []  # refused earlier by the scheme rule unless the policy allows ssh
    try:
        parts = urlsplit(url if "://" in url else "https://" + url.split(":", 1)[1])
        host = parts.hostname or ""
    except ValueError:
        raise MirrorError(f"رابط غير صالح: {redact(url)}") from None
    if not host:
        raise MirrorError(f"رابط بلا مضيف: {redact(url)}")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as e:
        raise MirrorError(f"تعذّر تحليل المضيف {host}: {redact(str(e))[:120]}") from None
    addresses = sorted({info[4][0] for info in infos})
    bad = [a for a in addresses if not _is_public(a)]
    if bad:
        raise MirrorError(
            f"وجهة غير عامة: {host} → {', '.join(bad[:3])} في {redact(url)}. "
            "المرايا لا تتصل بعناوين داخلية أو محجوزة.")
    return addresses


def _scheme(url: str) -> str:
    if "://" in url:
        return url.split("://", 1)[0].lower()
    if re.match(r"^[\w.-]+@[\w.-]+:", url):  # scp-like ssh: user@host:path
        return "ssh"
    return "file"  # a plain filesystem path is the local transport, gated by allow_file


def _check_scheme(url: str, policy: Policy) -> None:
    scheme = _scheme(url)
    if scheme == "file" and not policy.allow_file:
        raise MirrorError(f"مسار محلي غير مسموح: {redact(url)}. فعّل allow_file صراحةً للمصادر المحلية.")
    if scheme not in policy.schemes():
        raise MirrorError(
            f"مخطط غير مسموح: {scheme} في {redact(url)}. المسموح: {', '.join(policy.schemes())}.")
    check_destination(url, policy)


def resolve_child_url(parent: str, url: str) -> str:
    """A submodule url relative to the parent's remote, the way git resolves `../x` in .gitmodules."""
    u = url.strip()
    if u.startswith("./") or u.startswith("../"):
        base = parent.rstrip("/")
        if "://" in base:
            scheme, rest = base.split("://", 1)
            joined = _posix_join(rest, u)
            return f"{scheme}://{joined}"
        if re.match(r"^[\w.-]+@[\w.-]+:", base):  # scp-like
            head, path = base.split(":", 1)
            return f"{head}:{_posix_join(path, u)}"
        if base.startswith("/"):  # a local absolute path keeps its root
            return "/" + _posix_join(base, u)
        return _posix_join(base, u)
    return u


def _posix_join(base: str, rel: str) -> str:
    parts = [p for p in base.split("/") if p not in ("", ".")]
    for seg in rel.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return "/".join(parts)


# ------------------------------------------------------------------ process helpers
def _git(args, cwd=None, *, policy=None, input_text=None, allow_fail=False, env=None,
         binary: bool = False) -> subprocess.CompletedProcess:
    """Run git with the caller's policy applied. Errors are raised with every URL redacted."""
    argv = ["git", "-c", "advice.detachedHead=false", "-c", "core.fsmonitor=false"]
    for item in (policy.extra_git_config if policy else ()):
        argv += ["-c", item]
    if policy and policy.proxy:
        argv += ["-c", f"http.proxy={policy.proxy}"]
    argv += list(args)
    run_env = dict(os.environ)
    run_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    run_env.setdefault("GIT_ASKPASS", "/bin/true")
    run_env.setdefault("LC_ALL", "C")
    if env:
        run_env.update(env)
    if policy and policy.proxy:  # git-lfs and any helper git spawns read the environment, not -c
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            run_env[k] = policy.proxy
        run_env.pop("NO_PROXY", None)
        run_env.pop("no_proxy", None)
    try:
        kwargs = {"text": False} if binary else {"text": True}
        payload = input_text.encode("utf-8") if (binary and input_text) else input_text
        cp = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True,
                            timeout=(policy.timeout if policy else 3600), input=payload, env=run_env, **kwargs)
    except subprocess.TimeoutExpired:
        raise MirrorError(f"انتهت المهلة في: git {redact(' '.join(args))}") from None
    except FileNotFoundError:
        raise MirrorError("git غير مثبّت.") from None
    if cp.returncode != 0 and not allow_fail:
        err = cp.stderr if not binary else (cp.stderr or b"").decode("utf-8", "replace")
        raise MirrorError(f"فشل git {redact(' '.join(str(a) for a in args))}: "
                          f"{redact(str(err or cp.stdout).strip())[:400]}")
    return cp


def _out(cp: subprocess.CompletedProcess) -> str:
    return (cp.stdout or "").strip()


# ------------------------------------------------------------------ paths
def confine(path, root) -> Path:
    """Refuse a destination that is not inside `root` (no `/`, no `..`, no symlink escape)."""
    p = Path(path).expanduser()
    r = Path(root).expanduser()
    r.mkdir(parents=True, exist_ok=True)
    rp = r.resolve()
    full = (rp / p).resolve() if not p.is_absolute() else p.resolve()
    if full != rp and rp not in full.parents:
        raise MirrorError(f"مسار خارج مجلد العمل المسموح: {path}")
    return full


# ------------------------------------------------------------------ hashing
def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_digest(evidence: dict) -> str:
    """The part of the evidence that describes CONTENT: equal upstream ⇒ equal digest, byte for byte.

    Timestamps, durations and paths are excluded on purpose — this is what idempotency is checked against.
    """
    core = {
        "schema": evidence.get("schema"),
        "upstream": evidence.get("upstream", {}).get("url"),
        "head": evidence.get("commit", {}).get("head"),
        "refs": sorted((r["ref"], r["sha"]) for r in evidence.get("history", {}).get("refs", [])),
        "shallow": evidence.get("history", {}).get("shallow"),
        "lfs": sorted((o["oid"], o["size"]) for o in evidence.get("lfs", {}).get("objects", [])),
        # The mirror path, the url fingerprint and the ref fingerprint are part of the digest on purpose: a record
        # edited to point at another directory or another ref set would otherwise hash to the same digest.
        "submodules": sorted((s.get("path"), s.get("commit"), s.get("name") or "",
                              s.get("url_fp") or url_fingerprint(s.get("url", "")),
                              s.get("mirror") or "", s.get("mirror_refs_fp") or "")
                             for s in evidence.get("submodules", [])),
        "gaps": sorted(evidence.get("gaps", [])),
    }
    blob = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ reading a mirrored repo
def _is_shallow(repo: Path) -> bool:
    return (repo / "shallow").exists()


def _refs(repo: Path, policy: Policy) -> list[dict]:
    cp = _git(["show-ref"], repo, policy=policy, allow_fail=True)
    rows = []
    for line in _out(cp).splitlines():
        sha, _, ref = line.partition(" ")
        ref = ref.strip()
        if not ref or ref == "HEAD":
            continue
        rows.append({"ref": ref, "sha": sha.strip()})
    rows.sort(key=lambda r: r["ref"])
    return rows


def _refs_fingerprint(refs: list[dict]) -> str:
    """The identity of a mirror's whole ref set: every name with its SHA, sorted, hashed.

    Counts are not identity. Another mirror can hold the same number of refs and the same number of commits,
    contain the pinned commit and pass fsck, and still be a different repository — so the record stores this
    value and verify()/recover() re-derive it from the mirror they find.
    """
    blob = json.dumps(sorted((r["ref"], r["sha"]) for r in refs), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _head_sha(repo: Path, policy: Policy) -> str:
    return _out(_git(["rev-parse", "HEAD"], repo, policy=policy))


def _fsck(repo: Path, policy: Policy) -> str:
    cp = _git(["fsck", "--strict", "--no-progress"], repo, policy=policy, allow_fail=True)
    if cp.returncode != 0:
        raise MirrorError(f"fsck فشل في {repo.name}: {redact(cp.stderr.strip())[:300]}")
    return "ok"


def _lfs_pointer_objects(repo: Path, policy: Policy, gaps: list[str]) -> dict[str, int]:
    """Every LFS pointer in the object database, with the content size it declares: {oid: bytes}."""
    cp = _git(["cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
              repo, policy=policy)
    rows = []
    for line in _out(cp).splitlines():
        parts = line.split(" ")
        if len(parts) != 3:
            continue
        rows.append(parts)
    if len(rows) > MAX_OBJECT_SCAN:
        gaps.append(f"object_scan_limited:{len(rows)}")
        return {}
    small = [r[0] for r in rows if r[1] == "blob" and 0 < int(r[2]) <= 1024]
    if not small:
        return {}
    batch = _git(["cat-file", "--batch"], repo, policy=policy, input_text="\n".join(small) + "\n", binary=True)
    found: dict[str, int] = {}
    raw = batch.stdout or b""
    pos = 0
    while pos < len(raw):
        nl = raw.find(b"\n", pos)
        if nl < 0:
            break
        header = raw[pos:nl].decode("ascii", "replace").split(" ")
        if len(header) != 3 or header[1] != "blob":
            break
        sha, size = header[0], int(header[2])
        body = raw[nl + 1: nl + 1 + size]
        pos = nl + 2 + size
        if not body.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
            continue
        oid = re.search(rb"\noid sha256:([0-9a-f]{64})\n", body)
        size = re.search(rb"\nsize (\d+)\n", body)
        if oid and size:
            found[oid.group(1).decode("ascii")] = int(size.group(1))
        elif oid:
            found[oid.group(1).decode("ascii")] = -1
    return found


def _lfs_object_problems(bundle: Path, oid: str, declared: int | None) -> list[str]:
    """Prove the object on disk is the object its Git pointer declares.

    `is_file()` and `open()` both follow a symlink, so a path inside the bundle that links to a file outside it —
    whose content happens to hash to the same oid — passed a hash-only check. Every path segment is refused if it
    is a link, the resolved path must stay inside the bundle, and the size must equal the size the pointer
    declares. `declared=None` skips the size comparison for a caller that has no pointer size to compare with.
    """
    base = Path(bundle).resolve()
    p = base
    for part in ("lfs", "objects", oid[:2], oid[2:4], oid):
        p = p / part
        if p.is_symlink():
            return [f"lfs_symlink:{oid}:{part}"]
    if not p.is_file():
        return [f"lfs_missing:{oid}"]
    if base not in p.resolve().parents:
        return [f"lfs_escapes_bundle:{oid}"]
    problems: list[str] = []
    actual = p.stat().st_size
    if declared is not None and actual != declared:
        # A size the pointer declares and a size the disk holds are two independent facts: an object of another
        # size is a different object even before hashing it.
        problems.append(f"lfs_disk_size_mismatch:{oid}:{actual}!={declared}")
    if _sha256_file(p) != oid:
        problems.append(f"lfs_corrupt:{oid}")
    return problems


def _lfs_inventory(repo: Path, lfs_dir: Path, policy: Policy, gaps: list[str]) -> dict:
    """Verify that every LFS pointer has its object, of the exact size the pointer declares."""
    pointers = _lfs_pointer_objects(repo, policy, gaps)
    listed = _out(_git(["lfs", "ls-files", "--all", "--long"], repo, policy=policy, allow_fail=True))
    listed_oids = set()
    for line in listed.splitlines():
        first = line.split(" ", 1)[0].strip()
        if re.fullmatch(r"[0-9a-f]{64}", first):
            listed_oids.add(first)
    missing: list[str] = []
    objects: dict[str, int] = {}
    hashed = 0
    for oid, size in sorted(pointers.items()):
        # One implementation for verify() and restore(): a link out of the bundle, a file of the wrong size and a
        # flipped byte are each a different finding, and a hash-only check would have accepted all three cases
        # where the content happens to match.
        problems = _lfs_object_problems(lfs_dir.parent, oid, size if size >= 0 else None)
        if problems:
            missing.append(f"{oid} ({problems[0]})")
            continue
        hashed += 1
        objects[oid] = size
    for oid in sorted(listed_oids - set(pointers)):
        # an oid the LFS index knows but no pointer in the object database explains: keep it, size from disk
        problems = _lfs_object_problems(lfs_dir.parent, oid, None)
        if problems:
            missing.append(f"{oid} ({problems[0]})")
        else:
            objects[oid] = (lfs_dir / "objects" / oid[:2] / oid[2:4] / oid).stat().st_size
            hashed += 1
    if missing:
        gaps.append("lfs_missing:" + ",".join(missing[:5]))
    return {
        "present": bool(pointers or listed_oids),
        "verified": not missing,
        "objects": [{"oid": k, "size": v} for k, v in sorted(objects.items())],
        "missing": missing,
        "pointers": len(pointers),
        "hashed": hashed,
    }


def _gitlinks(repo: Path, ref: str, policy: Policy) -> list[tuple[str, str]]:
    """(path, commit) of every submodule gitlink in the tree of `ref`."""
    cp = _git(["ls-tree", "-r", "-z", ref], repo, policy=policy, allow_fail=True)
    rows = []
    for chunk in (cp.stdout or "").split("\x00"):
        if not chunk.strip():
            continue
        meta, _, path = chunk.partition("\t")
        parts = meta.split(" ")
        if len(parts) == 3 and parts[1] == "commit":
            rows.append((path, parts[2]))
    return rows


def _gitmodules(repo: Path, ref: str, policy: Policy) -> dict[str, dict]:
    """submodule name -> {path, url} from the .gitmodules at `ref` (parsed by git, not by regex)."""
    raw = _git(["cat-file", "-p", f"{ref}:.gitmodules"], repo, policy=policy, allow_fail=True)
    if raw.returncode != 0 or not raw.stdout:
        return {}
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".gitmodules", delete=False, encoding="utf-8") as fh:
        fh.write(raw.stdout)
        tmp = fh.name
    try:
        cp = _git(["config", "-f", tmp, "--get-regexp", r"^submodule\..*\.(path|url)$"], repo, policy=policy,
                  allow_fail=True)
    finally:
        os.unlink(tmp)
    out: dict[str, dict] = {}
    for line in _out(cp).splitlines():
        key, _, value = line.partition(" ")
        m = re.match(r"^submodule\.(.+)\.(path|url)$", key)
        if not m:
            continue
        out.setdefault(m.group(1), {})[m.group(2)] = value
    return out


# ------------------------------------------------------------------ mirror
def mirror(source: str, dest, *, workroot, policy: Policy | None = None, expected_sha: str | None = None) -> dict:
    """Create or refresh a mirror bundle of `source` under `dest`; return its evidence.

    The refresh is staged: the new bundle is built and checked in a sibling directory and only swapped in when
    every check has passed. A failure at any point — a fetch that worked and a submodule that did not, an
    expected SHA that does not match — leaves the previous bundle exactly as it was, because nothing ever wrote
    into it.
    """
    policy = policy or Policy()
    _check_scheme(source, policy)
    if expected_sha and not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        raise MirrorError("expected_sha يجب أن يكون 40 خانة سداسية عشرية.")
    root = confine(dest, workroot)
    if root.exists() and any(root.iterdir()) and not (root / MARKER).is_file():
        raise MirrorError(f"المجلد {root.name} غير فارغ وليس مرآة أنشأتها هذه الأداة؛ لن أدهسه.")
    root.parent.mkdir(parents=True, exist_ok=True)
    if _stale_dirs(root):
        # a previous run may have died between the two renames of _swap_in (or left a staging directory behind)
        try:
            recover(root, workroot=root.parent, policy=policy)
        except MirrorError as e:
            raise MirrorError(f"تعذّر استعادة الحزمة السابقة: {e}") from None

    staging = root.parent / f".{root.name}.staging-{os.getpid()}-{time.monotonic_ns()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        evidence = _build_bundle(staging, root if root.exists() else None, source, policy, expected_sha)
        _swap_in(staging, root)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return evidence


def _swap_in(staging: Path, root: Path) -> None:
    """Replace the bundle with the staged one, in two renames.

    Recoverable, not atomic: between the two renames the path does not exist, and a crash there leaves the
    previous bundle in a `.<name>.old-*` directory. The next run calls _recover_bundle() and puts a sound copy
    back; an unsound one is never adopted. That is the guarantee this code can make, and the docs say exactly
    that instead of calling the swap atomic.
    """
    if not root.exists():
        os.replace(staging, root)
        return
    trash = root.parent / f".{root.name}.old-{os.getpid()}-{time.monotonic_ns()}"
    os.replace(root, trash)
    try:
        os.replace(staging, root)
    except BaseException:
        if not root.exists() and trash.exists():
            os.replace(trash, root)  # put the previous bundle back: it is still complete
        raise
    shutil.rmtree(trash, ignore_errors=True)


def _soundness_problems(path: Path, evidence: dict, policy: Policy) -> list[str]:
    """Derive what the bundle actually holds and compare it with the record — the record is not the truth.

    The record hashing to itself only proves the file was not edited: a record can be resealed after deleting an
    entry, and then it is internally consistent and wrong. So this walks the Git content itself — every ref, every
    LFS pointer in the object database, every gitlink and `.gitmodules` of every ref — and refuses a bundle whose
    content and record disagree in either direction, whose LFS objects are missing, corrupt, unrecorded or stray,
    or whose submodule mirror is absent, shallow, broken or drifted.
    """
    problems: list[str] = []
    repo = path / "repo.git"
    if not repo.is_dir():
        return ["repo_missing"]
    if _is_shallow(repo):
        problems.append("repo_shallow")
    try:
        _fsck(repo, policy)
    except MirrorError:
        return problems + ["repo_fsck"]
    if _head_sha(repo, policy) != (evidence.get("commit") or {}).get("head"):
        problems.append("head_mismatch")

    # ---- refs: every ref the record claims, compared with the ones the repository really has
    actual_refs = sorted((r["ref"], r["sha"]) for r in _refs(repo, policy))
    recorded_refs = sorted((r.get("ref"), r.get("sha")) for r in (evidence.get("history") or {}).get("refs", []))
    if actual_refs != recorded_refs:
        missing = sorted(set(recorded_refs) - set(actual_refs))
        extra = sorted(set(actual_refs) - set(recorded_refs))
        problems.append("refs_mismatch:" + ";".join(
            [f"missing:{r}@{s[:12]}" for r, s in missing[:3]] + [f"unrecorded:{r}@{s[:12]}" for r, s in extra[:3]]))

    # ---- LFS: the pointers in the object database are the source of truth, not the record's list
    scan_gaps: list[str] = []
    actual_lfs = _lfs_pointer_objects(repo, policy, scan_gaps)
    if any(g.startswith("object_scan_limited") for g in scan_gaps):
        # without a full scan nothing about LFS can be proven, and "could not prove" is not "sound"
        problems.append("lfs_scan_limited")
    recorded_lfs = {o.get("oid"): o.get("size") for o in (evidence.get("lfs") or {}).get("objects", [])}
    for oid, size in sorted(actual_lfs.items()):
        if oid not in recorded_lfs:
            problems.append(f"lfs_unrecorded:{oid}")
        elif size >= 0 and recorded_lfs[oid] != size:
            problems.append(f"lfs_size_mismatch:{oid}")
        if size < 0:
            # a pointer with no size line cannot be held to a size, so it can never be proof of content
            problems.append(f"lfs_size_undeclared:{oid}")
        # The record's copy of the size is not the standard: the object on disk is checked against the size the
        # Git pointer declares, and refused if it is a link out of the bundle.
        problems.extend(_lfs_object_problems(path, oid, size if size >= 0 else None))
    for oid in sorted(k for k in recorded_lfs if k not in actual_lfs):
        problems.append(f"lfs_pointer_missing:{oid}")
    objects_dir = path / "lfs" / "objects"
    if objects_dir.is_symlink():
        # the stray-object walk below would otherwise follow the link out of the bundle
        problems.append("lfs_objects_symlink")
    elif objects_dir.is_dir():
        for f in objects_dir.glob("*/*/*"):
            if f.is_file() and f.name not in actual_lfs:
                problems.append(f"lfs_extra_object:{f.name}")

    # ---- submodules: gitlinks and .gitmodules of EVERY ref, compared with the record in both directions
    recorded_subs: dict[tuple, dict] = {}
    for e in evidence.get("submodules", []):
        key = (e.get("path"), e.get("commit"), e.get("name") or e.get("path"),
               e.get("url_fp") or url_fingerprint(e.get("url", "")))
        recorded_subs[key] = e
    actual_subs: dict[tuple, None] = {}
    for ref, _sha in actual_refs:
        mods = _gitmodules(repo, ref, policy)
        by_path = {v.get("path"): (n, v) for n, v in mods.items() if v.get("path")}
        for spath, commit in _gitlinks(repo, ref, policy):
            name, entry = by_path.get(spath, (None, {}))
            url = entry.get("url") or ""
            actual_subs[(spath, commit, name or spath, url_fingerprint(url))] = None
    for key in sorted(set(actual_subs) - set(recorded_subs)):
        problems.append(f"submodule_unrecorded:{key[0]}@{str(key[1])[:12]}")
    for key in sorted(set(recorded_subs) - set(actual_subs)):
        problems.append(f"submodule_stale_record:{key[0]}@{str(key[1])[:12]}")

    for key, e in sorted(recorded_subs.items()):
        if not e.get("mirror"):
            problems.append(f"submodule_unmirrored:{e.get('path')}")
            continue
        # Required for every record that names a mirror, whatever else the record says: a record can be resealed
        # with BOTH "mirror_refs" and "mirror_refs_fp" deleted, and then nothing left in it claims a ref identity —
        # so the absence of the fingerprint is itself the gap, not something inferred from the counts.
        if not e.get("mirror_refs_fp"):
            problems.append(f"submodule_refs_fingerprint_missing:{e.get('path')}")
        try:
            target = _confined(path, e["mirror"], f"مرآة {e.get('path')}")
        except MirrorError:
            problems.append(f"submodule_mirror_escapes_bundle:{e.get('path')}")
            continue
        if not target.is_dir():
            problems.append(f"submodule_mirror_missing:{e.get('path')}")
            problems.append(f"submodule_commit_missing:{e.get('path')}:{e.get('commit')}")
            continue
        if _is_shallow(target):
            problems.append(f"submodule_shallow:{e.get('path')}")
        try:
            _fsck(target, policy)
        except MirrorError:
            problems.append(f"submodule_fsck:{e.get('path')}")
        if _git(["cat-file", "-e", f"{e['commit']}^{{commit}}"], target, policy=policy,
                 allow_fail=True).returncode != 0:
            problems.append(f"submodule_commit_missing:{e.get('path')}:{e.get('commit')}")
        audit = _audit_mirror(target, policy)
        drift = [k for k in ("mirror_refs", "mirror_refs_fp", "mirror_commits", "mirror_fsck", "mirror_shallow")
                 if k in e and audit.get(k.replace("mirror_", "")) != e[k]]
        if drift:
            problems.append(f"submodule_history_drift:{e.get('path')}:{','.join(drift)}")
    return problems


def _bundle_is_sound(path: Path, policy: Policy) -> bool:
    """A copy worth adopting: a record that hashes to its own digest, and content that passes every check."""
    try:
        evidence = json.loads((path / MARKER).read_text(encoding="utf-8"))
        _check_record(evidence)
    except (OSError, ValueError, MirrorError):
        return False
    return not _soundness_problems(path, evidence, policy)


def _stale_dirs(root: Path) -> list[Path]:
    found = list(root.parent.glob(f".{root.name}.old-*")) + list(root.parent.glob(f".{root.name}.staging-*"))
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def recover(bundle, *, workroot=None, policy: Policy | None = None) -> dict:
    """Repair a bundle left behind by an interrupted swap.

    Nothing is deleted until the copy that survives has passed every content check: an unsound current bundle is
    replaced by a sound leftover (or refused), never kept while a good backup is thrown away.
    """
    policy = policy or Policy(allow_file=True)
    root = confine(bundle, workroot) if workroot else Path(bundle).resolve()
    stale = _stale_dirs(root)
    if not stale:
        return {"action": "none", "reason": "لا متبقيات" if root.exists() else "لا حزمة ولا متبقيات"}

    current_sound = False
    if root.exists() and (root / MARKER).is_file():
        try:
            record = json.loads((root / MARKER).read_text(encoding="utf-8"))
            _check_record(record)
            current_sound = not _soundness_problems(root, record, policy)
        except (OSError, ValueError, MirrorError):
            current_sound = False
    if current_sound:
        for d in stale:
            shutil.rmtree(d, ignore_errors=True)
        return {"action": "cleaned", "reason": "الحزمة الحالية سليمة؛ حُذفت المتبقيات"}

    for cand in stale:
        if not _bundle_is_sound(cand, policy):
            continue
        if root.exists():
            retired = root.parent / f".{root.name}.old-{os.getpid()}-{time.monotonic_ns()}"
            os.replace(root, retired)
            try:
                os.replace(cand, root)
            except BaseException:
                if not root.exists():
                    os.replace(retired, root)
                raise
            shutil.rmtree(retired, ignore_errors=True)
        else:
            os.replace(cand, root)
        for d in _stale_dirs(root):
            shutil.rmtree(d, ignore_errors=True)
        return {"action": "restored", "from": cand.name, "digest": load_evidence(root).get("digest")}

    raise MirrorError("لا نسخة سليمة بين المتبقيات: " + ", ".join(p.name for p in stale) + ". لم أحذف شيئًا.")


def _seed(previous: Path, staging: Path) -> Path | None:
    """Carry the previous bundle into the staging directory (cheap hardlinks), so a refresh fetches, not re-copies."""
    repo = staging / "repo.git"
    prev_repo = previous / "repo.git" if previous else None
    if prev_repo and prev_repo.is_dir():
        _git(["clone", "--mirror", "--no-local", str(prev_repo), str(repo)], policy=Policy(allow_file=True))
    for name in ("submodules", "lfs"):
        src = previous / name if previous else None
        if src and src.is_dir():
            shutil.copytree(src, staging / name, copy_function=_link_or_copy, dirs_exist_ok=True)
    return prev_repo


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst)


def _build_bundle(root: Path, previous: Path | None, source: str, policy: Policy,
                  expected_sha: str | None) -> dict:
    """Build the whole bundle inside `root` (a staging directory) and return its evidence. Nothing outside it is touched."""
    gaps: list[str] = []
    repo = root / "repo.git"
    prev_repo = _seed(previous, root) if previous else None
    if not repo.exists():
        _git(["clone", "--mirror", "--no-local", source, str(repo)], policy=policy)
    else:
        _git(["remote", "set-url", "origin", source], repo, policy=policy)
        # No allow_fail on purpose: a refresh that silently failed would leave the previous evidence looking fresh.
        _git(["fetch", "--prune", "--tags", "--force", "origin", "+refs/*:refs/*"], repo, policy=policy)

    if _is_shallow(repo):
        raise MirrorError("المرآة shallow — سياق git التاريخي غير محفوظ؛ ارفض وقارن مع المصدر.")
    _fsck(repo, policy)
    head = _head_sha(repo, policy)
    if expected_sha and head != expected_sha:
        raise MirrorError(f"الـSHA المثبت {expected_sha} لا يطابق رأس المصدر {head}.")

    lfs_dir = root / "lfs"
    lfs_dir.mkdir(exist_ok=True)
    if policy.require_lfs:
        _git(["lfs", "fetch", "--all"], repo, policy=policy, allow_fail=True)
        _harvest_lfs(repo, lfs_dir)

    subs = _mirror_submodules(root, repo, source, policy, gaps)

    evidence = {
        "schema": SCHEMA,
        "tool": TOOL,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "upstream": {"url": redact(source), "scheme": _scheme(source)},
        "policy": {"schemes": list(policy.schemes()), "max_submodule_depth": policy.max_submodule_depth,
                   "egress_guard": "proxy-enforced" if policy.proxy else "dns-check-only"},
        "commit": {"head": head, "expected": expected_sha,
                   "match": None if not expected_sha else head == expected_sha},
        "history": {"shallow": False, "commits": int(_out(_git(["rev-list", "--all", "--count"], repo,
                                                              policy=policy)) or 0),
                    "refs": _refs(repo, policy)},
        "integrity": {"fsck": "ok"},
        "lfs": _lfs_inventory(repo, lfs_dir, policy, gaps),
        "submodules": subs,
        "gaps": gaps,
    }
    evidence["digest"] = canonical_digest(evidence)
    (root / MARKER).write_text(json.dumps(evidence, ensure_ascii=False, indent=1), encoding="utf-8")
    return evidence


def _harvest_lfs(repo: Path, lfs_dir: Path) -> None:
    """Copy the bare repo's LFS objects into the bundle so a restore needs only the bundle."""
    src = repo / "lfs" / "objects"
    if not src.is_dir():
        return
    for fan in src.iterdir():
        if not fan.is_dir():
            continue
        for sub in fan.iterdir():
            if not sub.is_dir():
                continue
            target = lfs_dir / "objects" / fan.name / sub.name
            target.mkdir(parents=True, exist_ok=True)
            for obj in sub.iterdir():
                if obj.is_file():
                    dst = target / obj.name
                    if not dst.exists() or dst.stat().st_size != obj.stat().st_size:
                        shutil.copy2(obj, dst)


def _mirror_submodules(root: Path, repo: Path, source: str, policy: Policy, gaps: list[str]) -> list[dict]:
    """Mirror every submodule repository referenced by any ref of the parent, and pin its commits.

    `.gitmodules` is read AT EACH REF, not once at HEAD: a submodule can be renamed, moved or re-pointed between
    branches, and a gitlink from a feature branch matched against HEAD's map would be pinned to the wrong
    repository. Each submodule mirror is then checked like the parent — full history, no shallow file, fsck — because
    the pinned commit existing proves nothing about the rest of that repository.
    """
    refs = [r["ref"] for r in _refs(repo, policy)]
    out: list[dict] = []
    seen: dict[tuple[str, str], dict] = {}
    mirrored: dict[str, dict] = {}
    for ref in refs:
        mods = _gitmodules(repo, ref, policy)
        by_path = {v.get("path"): (name, v) for name, v in mods.items() if v.get("path")}
        for path, commit in _gitlinks(repo, ref, policy):
            name, entry = by_path.get(path, (None, {}))
            url = entry.get("url") or ""
            if not url:
                gaps.append(f"submodule_url_unknown:{path}@{ref}")
                continue
            # Identity is (path, gitlink commit, name, url), never (path, commit) alone: the same gitlink can
            # legitimately point at two different repositories under the same name and path, and merging those
            # records would let a restore pick the other branch's source.
            key = (path, commit, name or path, url_fingerprint(url))
            if key in seen:
                seen[key].setdefault("refs", []).append(ref)
                continue
            record = {"path": path, "name": name, "url": redact(url), "url_fp": url_fingerprint(url),
                      "commit": commit, "refs": [ref], "mirror": None, "present": False}
            seen[key] = record
            out.append(record)
            if "?" in url or "#" in url:
                # redaction drops the query, so a url that carries one has no faithful identity: refuse it rather
                # than half-identify a source (the fingerprint keeps records apart; this keeps the bundle honest).
                gaps.append(f"submodule_url_query_refused:{path}")
                continue
            # A different url for the same (path, commit, name) is legitimate upstream content — two branches,
            # two sources — so both records are kept and the restored tree decides between them.
            if policy.max_submodule_depth < 1:
                gaps.append(f"submodule_not_mirrored:{path}")
                continue
            resolved = resolve_child_url(source, url)
            try:
                _check_scheme(resolved, policy)
            except MirrorError as e:
                gaps.append(f"submodule_scheme:{path}:{e}")
                continue
            slug = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12]
            record["resolved"] = redact(resolved)
            record["mirror"] = f"submodules/{slug}.git"
            target = root / "submodules" / f"{slug}.git"
            if slug not in mirrored:
                if not target.exists():
                    _git(["clone", "--mirror", "--no-local", resolved, str(target)], policy=policy)
                else:
                    # an existing submodule mirror must be refreshed too, or a project that moved to a newer
                    # submodule commit would keep a mirror that cannot serve it
                    _git(["remote", "set-url", "origin", resolved], target, policy=policy)
                    _git(["fetch", "--prune", "--tags", "--force", "origin", "+refs/*:refs/*"], target,
                         policy=policy)
                info = _audit_mirror(target, policy)
                mirrored[slug] = info
                if info["shallow"]:
                    gaps.append(f"submodule_shallow:{path}")
                if info["fsck"] != "ok":
                    gaps.append(f"submodule_fsck_failed:{path}")
            # Every record that points at this mirror carries its identity, not only the first one: a second
            # submodule entry for the same path at another commit shares the mirror and must prove it too.
            info = mirrored[slug]
            record["mirror_refs"] = info["refs"]
            record["mirror_refs_fp"] = info["refs_fp"]
            record["mirror_commits"] = info["commits"]
            record["mirror_fsck"] = info["fsck"]
            record["mirror_shallow"] = info["shallow"]
            record["present"] = (_git(["cat-file", "-e", f"{commit}^{{commit}}"], target, policy=policy,
                                      allow_fail=True).returncode == 0)
            if not record["present"]:
                gaps.append(f"submodule_commit_missing:{path}:{commit}")
            if _gitlinks(target, _head_sha(target, policy), policy):
                gaps.append(f"nested_submodules_not_mirrored:{path}")
    out.sort(key=lambda s: (s["path"], s["commit"]))
    return out


def _audit_mirror(repo: Path, policy: Policy) -> dict:
    """What a submodule mirror has to prove too: full history, no shallow file, an intact object database.

    The refs are counted AND fingerprinted: the count says how many, the fingerprint says which ones, and only
    the second can tell this mirror from another one built to look the same.
    """
    shallow = _is_shallow(repo)
    fsck = "shallow"
    if not shallow:
        try:
            fsck = _fsck(repo, policy)
        except MirrorError:
            fsck = "failed"
    refs = _refs(repo, policy)
    return {"shallow": shallow, "fsck": fsck,
            "refs": len(refs), "refs_fp": _refs_fingerprint(refs),
            "commits": int(_out(_git(["rev-list", "--all", "--count"], repo, policy=policy)) or 0)}


# ------------------------------------------------------------------ verify (no upstream touched)
def load_evidence(bundle, *, check_digest: bool = False) -> dict:
    p = Path(bundle) / MARKER
    if not p.is_file():
        raise MirrorError(f"لا يوجد سجل إثبات في {Path(bundle).name}.")
    try:
        record = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        raise MirrorError(f"سجل الإثبات غير صالح: {str(e)[:120]}") from None
    if not isinstance(record, dict):
        raise MirrorError("سجل الإثبات ليس كائنًا.")
    if check_digest:
        _check_record(record)
    return record


def _check_record(record: dict) -> None:
    """A record is trusted only if its schema matches and it still hashes to its own digest.

    Anything that reads a mirror path out of the record goes through this first: a hand-edited record could
    otherwise point `restore` at a repository outside the bundle, and checking after the clone would be too late.
    """
    if record.get("schema") != SCHEMA:
        raise MirrorError("مخطط سجل الإثبات غير معروف؛ لن أعتمد عليه.")
    if record.get("digest") != canonical_digest(record):
        raise MirrorError("سجل الإثبات لا يطابق بصمته (عُدِّل بعد الكتابة)؛ لن أعتمد عليه.")


def _confined(root: Path, rel, what: str) -> Path:
    """Resolve a path taken from the record and refuse anything that leaves the bundle.

    Absolute paths, `..` segments, and a symlink whose target is outside are refused before Git ever runs.
    """
    if not isinstance(rel, str) or not rel.strip():
        raise MirrorError(f"{what}: مسار مفقود في السجل.")
    if os.path.isabs(rel) or re.match(r"^[A-Za-z]:[\\/]", rel):
        raise MirrorError(f"{what}: مسار مطلق مرفوض ({rel}).")
    if any(part in ("..", "") for part in Path(rel).parts):
        raise MirrorError(f"{what}: مسار يحتوي '..' مرفوض ({rel}).")
    base = Path(root).resolve()
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise MirrorError(f"{what}: المسار {rel} يخرج من الحزمة (يشير إلى {target}).")
    return target


def verify(bundle, *, workroot=None, policy: Policy | None = None) -> dict:
    """Re-derive the content evidence from the bundle alone and compare it with the stored record."""
    policy = policy or Policy(allow_file=True)
    root = confine(bundle, workroot) if workroot else Path(bundle).resolve()
    stored = load_evidence(root)
    gaps: list[str] = []
    repo = root / "repo.git"
    if not repo.is_dir():
        raise MirrorError("repo.git مفقود من المرآة.")
    if _is_shallow(repo):
        raise MirrorError("المرآة shallow.")
    _fsck(repo, policy)
    now = {
        "schema": stored.get("schema"),
        "upstream": {"url": stored.get("upstream", {}).get("url")},
        "commit": {"head": _head_sha(repo, policy)},
        "history": {"shallow": False, "refs": _refs(repo, policy)},
        "lfs": _lfs_inventory(repo, root / "lfs", policy, gaps),
        "submodules": [],
        "gaps": gaps,
    }
    for entry in stored.get("submodules", []):
        try:
            target = _confined(root, entry["mirror"], f"مرآة {entry['path']}") if entry.get("mirror") else None
        except MirrorError:
            target = None
            gaps.append(f"submodule_mirror_escapes_bundle:{entry['path']}")
        present = bool(target and target.is_dir() and _git(["cat-file", "-e", f"{entry['commit']}^{{commit}}"],
                                                           target, policy=policy, allow_fail=True).returncode == 0)
        if not present:
            pass  # reported by _soundness_problems below, which derives the same thing from the content
        # The pinned commit being present says nothing about the rest of that repository: re-audit it and compare
        # with what the mirror recorded, so a shallow or truncated submodule mirror cannot pass a verify().
        audit = _audit_mirror(target, policy) if (target and target.is_dir()) else {}
        drift = []
        for key in ("mirror_refs", "mirror_refs_fp", "mirror_commits", "mirror_fsck", "mirror_shallow"):
            if key in entry and audit.get(key.replace("mirror_", "")) != entry[key]:
                drift.append(key)
        # drift is reported by _soundness_problems, so verify and recovery apply one standard
        now["submodules"].append({"path": entry["path"], "commit": entry["commit"], "present": present,
                                  # carried so the digest of this record is comparable with the stored one
                                  "name": entry.get("name"), "url_fp": entry.get("url_fp"),
                                  "mirror": entry.get("mirror"),
                                  "mirror_refs": audit.get("refs"), "mirror_refs_fp": audit.get("refs_fp"),
                                  "mirror_commits": audit.get("commits"),
                                  "mirror_fsck": audit.get("fsck"), "mirror_shallow": audit.get("shallow"),
                                  "drift": drift})
    now["digest"] = canonical_digest(now)
    now["stored_digest"] = stored.get("digest")
    now["matches"] = now["digest"] == stored.get("digest")
    # One standard for verify and recover: problems derived from the content, compared with the record in both
    # directions, plus the digest comparison (which only catches an edit that was not resealed).
    problems = _soundness_problems(root, stored, policy)
    if not now["matches"]:
        problems.append("digest_mismatch")
    # "matches" answers "is this bundle sound and identical to its record", not "is the digest equal": a bundle
    # that lost an LFS object matches its record perfectly and is still unusable.
    now["matches"] = not problems
    now["gaps"] = problems
    return now


# ------------------------------------------------------------------ restore (offline)
def restore(bundle, work, *, workroot=None, policy: Policy | None = None, ref: str | None = None) -> dict:
    """Rebuild a working tree from the bundle alone, with the network forbidden, and verify it.

    The upstream is never consulted: `GIT_ALLOW_PROTOCOL=file` is the only protocol left open, and every
    submodule url is overridden to the bundle's own mirror, so an untrusted `.gitmodules` cannot reach out.
    """
    policy = policy or Policy(allow_file=True)
    root = confine(bundle, workroot) if workroot else Path(bundle).resolve()
    evidence = load_evidence(root, check_digest=True)  # an edited record is refused, not interpreted
    _assert_evidence_consistent(evidence)  # refuse a contradictory record before any work is done
    target = confine(work, workroot) if workroot else Path(work).resolve()
    if target.exists() and any(target.iterdir()):
        raise MirrorError(f"مجلد الاستعادة {target.name} غير فارغ.")
    target.parent.mkdir(parents=True, exist_ok=True)

    offline = {"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"}
    _git(["clone", "--no-checkout", str(root / "repo.git"), str(target)],
         policy=Policy(**{**policy.__dict__, "allow_file": True}), env=offline)

    # which commit this restore is for: HEAD unless the caller asked for a branch or tag of the mirror
    commit = evidence["commit"]["head"]
    if ref:
        cp = _git(["rev-parse", "--verify", f"{ref}^{{commit}}"], root / "repo.git", policy=policy, allow_fail=True)
        if cp.returncode != 0:
            raise MirrorError(f"المرجع {ref} غير موجود في المرآة.")
        commit = _out(cp)
    _git(["checkout", "--force", commit], target, policy=policy, allow_fail=True, env=offline)

    # Trust boundary: the .gitmodules in the restored tree is upstream content. Every submodule it names must be
    # one this bundle mirrored, and its url must be the one recorded — otherwise a project could add a submodule
    # pointing anywhere (a file:// path outside the bundle included) and `git submodule update` would follow it.
    #
    # The record is selected by PATH + GITLINK COMMIT + NAME, never by name alone: the same submodule can be
    # re-pointed between branches, so one name can hold several records and the restored commit decides which.
    tree_mods = _worktree_gitmodules(target, policy)
    links = dict(_gitlinks(root / "repo.git", commit, policy))
    by_path: dict[str, list[dict]] = {}
    for e in evidence.get("submodules", []):
        by_path.setdefault(e["path"], []).append(e)
    configured: dict[str, dict] = {}
    unknown: list[str] = []
    mismatched: list[str] = []
    ambiguous: list[str] = []
    for path, link in sorted(links.items()):
        name = next((n for n, v in tree_mods.items() if v.get("path") == path), None)
        if name is None:
            unknown.append(path)
            continue
        # Exactly one record must match all four parts. A near miss is never followed by a guess: an ambiguous
        # or unmatched submodule refuses the restore instead of picking the other branch's source.
        tree_raw = tree_mods[name].get("url", "")
        tree_fp = url_fingerprint(tree_raw)
        exact = [e for e in by_path.get(path, [])
                 if e["commit"] == link and (e.get("name") or e["path"]) == name
                 and (e.get("url_fp") or url_fingerprint(e.get("url", ""))) == tree_fp]
        if len(exact) != 1:
            if len(exact) > 1:
                ambiguous.append(f"{path}@{commit[:12]}")
            elif any(e["commit"] == link for e in by_path.get(path, [])):
                mismatched.append(f"{path} ({redact(tree_raw)})")
            else:
                unknown.append(f"{path}@{commit[:12]}")
            continue
        pick = exact[0]
        # Trusted only if the bundle holds a mirror for THIS commit and url: an entry the mirror recorded as a
        # gap is exactly the case where git would otherwise fall back to the url in .gitmodules.
        if not pick.get("mirror"):
            unknown.append(f"{path}@{commit[:12]}")
            continue
        local = _confined(root, pick["mirror"], f"مرآة {path}")
        # keyed by the submodule NAME git uses, not by its path: they are allowed to differ
        _git(["config", f"submodule.{name}.url", str(local)], target, policy=policy)
        _git(["config", f"submodule.{name}.active", "true"], target, policy=policy)
        _git(["config", f"submodule.{name}.update", "checkout"], target, policy=policy)
        configured[name] = pick
    if unknown or mismatched or ambiguous:
        raise MirrorError(
            "الاستعادة رفضت .gitmodules في الشجرة: "
            + ("submodules غير موجودة في الحزمة: " + ", ".join(unknown) + ". " if unknown else "")
            + ("عناوين لا تطابق السجل: " + ", ".join(mismatched) + ". " if mismatched else "")
            + ("التباس في السجلات: " + ", ".join(ambiguous) + ". " if ambiguous else "")
            + "لا تُتبع عناوين المصدر الأصلي، ولا يُخمَّن سجل عند التباس.")

    # --init only: a recursive walk would descend into nested .gitmodules that this bundle never mirrored
    sub = _git(["submodule", "update", "--init"], target, policy=policy, allow_fail=True, env=offline)

    lfs = _materialise_lfs(target, root)
    return _verify_restore(target, evidence, sub, policy, lfs, root,
                           sorted(configured.values(), key=lambda e: e["path"]), commit)


def _verify_restore(target: Path, evidence: dict, sub: subprocess.CompletedProcess, policy: Policy,
                    lfs: dict, bundle_root: Path, used: list[dict], commit: str) -> dict:
    head = _out(_git(["rev-parse", "HEAD"], target, policy=policy, allow_fail=True))
    want = commit
    out_refs: dict[str, str] = {}
    for line in _out(_git(["for-each-ref", "--format=%(refname) %(objectname)"], target, policy=policy,
                          allow_fail=True)).splitlines():
        ref, _, sha = line.partition(" ")
        out_refs[ref.strip()] = sha.strip()
    missing_refs: list[str] = []
    for row in evidence["history"]["refs"]:
        ref, sha = row["ref"], row["sha"]
        if ref.startswith("refs/heads/"):
            got = out_refs.get("refs/remotes/origin/" + ref[len("refs/heads/"):])
            if got is None:
                got = out_refs.get(ref)
        elif ref.startswith("refs/tags/"):
            got = out_refs.get(ref)
        else:
            got = out_refs.get(ref)
        if got != sha:
            missing_refs.append(f"{ref} (متوقع {sha[:12]}, وجد {str(got)[:12]})")

    # The materialisation already hashed every file against its oid; here the count must also match the record.
    declared = {o["oid"]: o["size"] for o in evidence.get("lfs", {}).get("objects", [])}
    lfs_missing = list(lfs["missing"])
    checked = lfs["files"]
    sizes_ok = not lfs["missing"]
    for oid, size in declared.items():
        found = _lfs_object_path(target, oid)
        if found and found.stat().st_size != size:
            sizes_ok = False
    if checked != len(declared):
        lfs_missing.append(f"عدد الملفات في نسخة الاستعادة {checked} بدل {len(declared)}")

    subs = []
    bundle_abs = Path(bundle_root).resolve()
    for entry in used:
        cp = _git(["submodule", "status", entry["path"]], target, policy=policy, allow_fail=True)
        line = (cp.stdout or "").rstrip("\n")  # the leading flag IS the answer: never strip it
        flag = line[:1]
        got = re.sub(r"^[ +\-U]", "", line)[:40]
        # where did this submodule actually come from? It must be the bundle's own mirror, never the upstream.
        origin = _out(_git(["config", "--get", "remote.origin.url"], target / entry["path"],
                           policy=policy, allow_fail=True))
        inside = False
        if origin:
            try:
                inside = Path(origin).resolve().is_relative_to(bundle_abs)
            except (OSError, ValueError):
                inside = False
        subs.append({"path": entry["path"], "commit": entry["commit"], "found": got,
                     "initialized": flag in (" ", "+"), "origin": redact(origin),
                     "origin_in_bundle": inside,
                     "matches": got == entry["commit"] and flag in (" ", "+") and inside})

    ok = (head == want and not missing_refs and not lfs_missing and sizes_ok
          and all(s["matches"] for s in subs) and sub.returncode == 0)
    return {
        "ok": ok,
        "head": head,
        "head_matches": head == want,
        "refs_missing": missing_refs,
        "lfs": {"files": checked, "missing": lfs_missing, "sizes_match": sizes_ok},
        "submodules": subs,
        "submodule_update_exit": sub.returncode,
        "network_allowed": False,
    }


def _assert_evidence_consistent(evidence: dict) -> None:
    """A record set that describes two different things as the same is refused before anything is cloned."""
    seen: dict[tuple, int] = {}
    for i, e in enumerate(evidence.get("submodules", [])):
        key = (e.get("path"), e.get("commit"), e.get("name") or e.get("path"),
               e.get("url_fp") or url_fingerprint(e.get("url", "")))
        if key in seen:
            raise MirrorError(
                f"التباس في السجلات: {e.get('path')}@{str(e.get('commit'))[:12]} مسجّل مرتين بلا ما يميّزه.")
        seen[key] = i


def _worktree_gitmodules(target: Path, policy: Policy) -> dict[str, dict]:
    """name -> {path, url} from the .gitmodules of the restored tree (upstream content: untrusted input)."""
    gm = target / ".gitmodules"
    if not gm.is_file():
        return {}
    cp = _git(["config", "-f", str(gm), "--get-regexp", r"^submodule\..*\.(path|url)$"], target,
              policy=policy, allow_fail=True)
    out: dict[str, dict] = {}
    for line in _out(cp).splitlines():
        key, _, value = line.partition(" ")
        m = re.match(r"^submodule\.(.+)\.(path|url)$", key)
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = value
    return out


def _materialise_lfs(target: Path, bundle: Path) -> dict:
    """Write every LFS file of the restored tree from the bundle, then prove it by hashing.

    An LFS oid is the sha256 of the content, so `sha256(written file) == oid` is a content proof, not a size
    check. A pointer left in place, a truncated object or a missing one is reported and fails the restore. The
    source object is proved first — a regular file inside the bundle, of the size the pointer declares — so a
    link out of the bundle cannot fill the restored tree with a file from outside it.
    """
    rows = _out(_git(["lfs", "ls-files", "--long"], target, policy=None, allow_fail=True))
    written, missing, corrupt = 0, [], []
    seen: set[tuple[str, str]] = set()
    for line in rows.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        oid, rel = parts[0].strip(), parts[2]
        if (oid, rel) in seen:
            continue
        seen.add((oid, rel))
        src = bundle / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
        dst = target / rel
        problems = _lfs_object_problems(bundle, oid, None)
        if problems:
            if any(p.startswith("lfs_corrupt") for p in problems):
                corrupt.append(rel)
            else:
                missing.append(rel)
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_symlink():
                dst.unlink()
            shutil.copy2(src, dst)
        except OSError:
            missing.append(rel)
            continue
        if _sha256_file(dst) != oid:
            corrupt.append(rel)
            continue
        written += 1
    return {"files": written, "missing": missing + corrupt, "corrupt": corrupt}


def _lfs_object_path(target: Path, oid: str) -> Path | None:
    for base in (target / ".git" / "lfs" / "objects", target / "lfs" / "objects"):
        p = base / oid[:2] / oid[2:4] / oid
        if p.is_file():
            return p
    return None


def _lfs_object_ok(target: Path, oid: str) -> bool:
    p = _lfs_object_path(target, oid)
    if not p:
        return False
    return p.stat().st_size > 0


# ------------------------------------------------------------------ CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.oss_mirror",
                                description="مرآة مشروع مع إثبات قابل للاستعادة (سياسة §4).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("mirror")
    m.add_argument("source")
    m.add_argument("dest")
    m.add_argument("--workroot", default=".")
    m.add_argument("--expected-sha")
    m.add_argument("--allow-file", action="store_true")
    m.add_argument("--proxy", default=None, help="http://host:port of the egress proxy (worker namespace)")
    v = sub.add_parser("verify")
    v.add_argument("bundle")
    v.add_argument("--workroot", default=None)
    rc = sub.add_parser("recover")
    rc.add_argument("bundle")
    rc.add_argument("--workroot", default=None)
    r = sub.add_parser("restore")
    r.add_argument("bundle")
    r.add_argument("work")
    r.add_argument("--workroot", default=None)
    r.add_argument("--ref", default=None, help="فرع أو وسم أو SHA داخل المرآة (الافتراضي رأس المصدر)")
    a = ap.parse_args(argv)

    proxy = getattr(a, "proxy", None)
    if proxy and not re.fullmatch(r"http://[0-9.]+:[0-9]{1,5}", proxy):
        print("--proxy يجب أن يكون http://IPv4:port", file=sys.stderr)
        return 2
    policy = Policy(allow_file=bool(getattr(a, "allow_file", False)), proxy=proxy)
    try:
        if a.cmd == "mirror":
            ev = mirror(a.source, a.dest, workroot=a.workroot, policy=policy, expected_sha=a.expected_sha)
            print(json.dumps({"digest": ev["digest"], "head": ev["commit"]["head"], "refs":
                              len(ev["history"]["refs"]), "lfs": len(ev["lfs"]["objects"]),
                              "submodules": len(ev["submodules"]), "gaps": ev["gaps"]}, ensure_ascii=False))
            return 1 if ev["gaps"] else 0
        if a.cmd == "recover":
            print(json.dumps(recover(a.bundle, workroot=a.workroot, policy=policy), ensure_ascii=False))
            return 0
        if a.cmd == "verify":
            res = verify(a.bundle, workroot=a.workroot, policy=policy)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res["matches"] and not res["gaps"] else 1
        res = restore(a.bundle, a.work, workroot=a.workroot, policy=policy, ref=a.ref)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 1
    except MirrorError as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
