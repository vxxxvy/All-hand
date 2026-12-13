"""Encrypted backup and restore of OSS mirror bundles (docs/environment/BUNDLE_BACKUP.md, Gate D).

backup:  <bundle dir>  ->  <name>.tar.age   (age, public-key recipients only: the backing-up host cannot decrypt)
                           <name>.manifest.json  (plain: SHA-256 of every file + of the plaintext tar + ciphertext)
restore: <name>.tar.age + identity file  ->  a NEW directory (refused if it exists: sound data is never replaced)

Restore order (fail closed, nothing appears at the target until every step passed):
  1. ciphertext SHA-256 equals the manifest;  2. age decrypts with the identity;  3. plaintext tar SHA-256 equals
  the manifest;  4. every member is a regular file or directory with a safe relative path (no absolute paths, '..',
  links, devices);  5. every extracted file's SHA-256 equals the manifest and no file is extra or missing;
  6. if it is an oss_mirror bundle (agos-mirror.json), oss_mirror.verify() must report matches=True;
  7. atomic rename of the staging directory to the target.
Deterministic: members sorted, mtime/uid/gid zeroed, so the same bundle gives the same tar bytes.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

SCHEMA = "agos-bundle-backup/1"


class BackupError(Exception):
    pass


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _age():
    exe = shutil.which("age")
    if not exe:
        raise BackupError("age is not installed")
    return exe


def deterministic_tar(src: Path) -> tuple[bytes, dict]:
    files: dict[str, str] = {}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in sorted(src.rglob("*"), key=lambda x: x.relative_to(src).as_posix()):
            rel = p.relative_to(src).as_posix()
            if p.is_symlink():
                raise BackupError(f"symlink in bundle refused: {rel}")
            ti = tarfile.TarInfo(rel)
            ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = 0, 0, 0, "", ""
            if p.is_dir():
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(ti)
            elif p.is_file():
                data = p.read_bytes()
                ti.size, ti.mode = len(data), 0o644
                tar.addfile(ti, io.BytesIO(data))
                files[rel] = _sha(data)
            else:
                raise BackupError(f"special file in bundle refused: {rel}")
    return buf.getvalue(), files


def backup(bundle: str | Path, out_prefix: str | Path, recipients: list[str]) -> dict:
    src = Path(bundle).resolve()
    if not src.is_dir():
        raise BackupError("bundle directory missing")
    if not recipients or not all(r.startswith("age1") for r in recipients):
        raise BackupError("age public-key recipients (age1...) required; passphrases and identities are refused")
    plain, files = deterministic_tar(src)
    out = Path(out_prefix)
    enc = out.with_name(out.name + ".tar.age")
    args = [_age(), "--encrypt", "-o", str(enc)]
    for r in recipients:
        args += ["-r", r]
    cp = subprocess.run(args, input=plain, capture_output=True)
    if cp.returncode != 0:
        raise BackupError("age encryption failed")
    manifest = {"schema": SCHEMA, "files": files, "tar_sha256": _sha(plain), "tar_bytes": len(plain),
                "ciphertext_sha256": _sha_file(enc), "recipients": sorted(recipients),
                "mirror_record": (src / "agos-mirror.json").exists()}
    man = out.with_name(out.name + ".manifest.json")
    man.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def _safe_member(m: tarfile.TarInfo) -> str:
    name = m.name
    pp = PurePosixPath(name)
    if pp.is_absolute() or ".." in pp.parts or name.startswith("/") or "\\" in name or not name:
        raise BackupError(f"unsafe path in archive: {name!r}")
    if not (m.isreg() or m.isdir()):
        raise BackupError(f"non-regular member refused: {name!r}")
    return pp.as_posix()


def restore(archive: str | Path, manifest_path: str | Path, identity: str | Path, target: str | Path,
            *, verify_mirror: bool = True) -> dict:
    enc, target = Path(archive), Path(target)
    if target.exists() or target.is_symlink():
        raise BackupError("target exists: restore never replaces existing data; choose a new directory")
    manifest = json.loads(Path(manifest_path).read_text())
    if manifest.get("schema") != SCHEMA:
        raise BackupError("unknown manifest schema")
    if _sha_file(enc) != manifest.get("ciphertext_sha256"):
        raise BackupError("ciphertext does not match the manifest")
    cp = subprocess.run([_age(), "--decrypt", "-i", str(identity), str(enc)], capture_output=True)
    if cp.returncode != 0:
        raise BackupError("age decryption failed (wrong identity or damaged archive)")
    plain = cp.stdout
    if _sha(plain) != manifest.get("tar_sha256"):
        raise BackupError("decrypted archive does not match the manifest")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".restore-", dir=target.parent))
    try:
        seen: dict[str, str] = {}
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:") as tar:
            for m in tar.getmembers():
                rel = _safe_member(m)
                dest = stage / rel
                if m.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                data = tar.extractfile(m).read()
                dest.write_bytes(data)
                seen[rel] = _sha(data)
        if seen != manifest.get("files"):
            missing = sorted(set(manifest.get("files", {})) - set(seen))
            extra = sorted(set(seen) - set(manifest.get("files", {})))
            raise BackupError(f"restored files differ from the manifest (missing {missing[:5]}, extra {extra[:5]})")
        result = {"files": len(seen), "mirror_verified": None}
        if verify_mirror and (stage / "agos-mirror.json").exists():
            from app import oss_mirror  # noqa: PLC0415
            ev = oss_mirror.verify(stage)
            if not ev.get("matches"):
                raise BackupError(f"restored mirror fails oss_mirror.verify: {ev.get('problems')}")
            result["mirror_verified"] = True
        os.rename(stage, target)
        return result
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
