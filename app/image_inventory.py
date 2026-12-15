"""Inventory of every OCI image reference the repository uses, checked against ``security/scan-targets.json``.

Why this exists (docs/readiness/BASELINE.md, findings 5.1 and 5.2): the previous check only read files ending in
``""``, ``.py``, ``.sh``, ``.yml`` or ``.yaml`` and skipped ``tests/`` entirely, so a digest-pinned image in a JSON or
TOML file, or in ``tests/integration/*.sh`` (the MinIO image of the ``offsite-backup`` workflow), escaped the scan.

Rules (deterministic, no model involved):

* Every Git-tracked or untracked-but-not-ignored text file is read (every file when not in a checkout), except the paths in ``reference_scan.exclude`` of ``scan-targets.json`` (each exclusion
  carries a written reason). Binary files (a NUL byte in the first 8 KiB) are skipped.
* JSON, TOML and YAML are parsed and only their string values are searched, so comments cannot create or hide a
  reference. If a file of these types does not parse, its raw text is searched instead (fail safe, never skip).
* Dockerfiles, shell, Python and every other text file are searched line by line; lines whose first non-blank
  character is ``#`` are comments and are ignored (a commented-out image is not used).
* File suffixes are compared case-insensitively (``.JSON`` is JSON).

``check`` fails when: a used image is not a scan target (missing); a scan target is used nowhere (orphan); the
consumers a target declares differ from where it is really used (a removed or moved use must be recorded); a built
image's Dockerfile ``FROM`` is not a declared base target; or a declared built image has no Dockerfile.
"""
from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS_FILE = "security/scan-targets.json"

# registry/repo[:tag]@sha256:<64 hex>. The repository part follows the OCI distribution grammar (lower case).
REF = re.compile(r"([a-z0-9][a-z0-9._/-]*(?::[0-9]+)?(?:/[a-z0-9._-]+)*(?::[\w][\w.-]{0,127})?@sha256:[0-9a-f]{64})(?![0-9a-f])")
FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.IGNORECASE | re.MULTILINE)
STRUCTURED = {".json": "json", ".toml": "toml", ".yml": "yaml", ".yaml": "yaml"}
ROLES = {"base", "direct"}


class InventoryError(ValueError):
    """scan-targets.json is malformed: the check fails closed."""


def load_targets(root: Path = ROOT) -> dict:
    path = root / TARGETS_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != 2:
        raise InventoryError(f"{TARGETS_FILE}: expected an object with \"schema\": 2")
    images = data.get("registry_images")
    if not isinstance(images, list) or not images:
        raise InventoryError(f"{TARGETS_FILE}: registry_images must be a non-empty list")
    seen = set()
    for i, img in enumerate(images):
        if not isinstance(img, dict) or not isinstance(img.get("ref"), str) or not REF.fullmatch(img["ref"]):
            raise InventoryError(f"{TARGETS_FILE}: registry_images[{i}].ref must be a digest-pinned reference")
        roles = img.get("roles")
        if not isinstance(roles, list) or not roles or not set(roles) <= ROLES:
            raise InventoryError(f"{TARGETS_FILE}: registry_images[{i}].roles must be a non-empty subset of {sorted(ROLES)}")
        if not isinstance(img.get("consumers"), list) or not img["consumers"]:
            raise InventoryError(f"{TARGETS_FILE}: registry_images[{i}].consumers must be a non-empty list of paths")
        if not str(img.get("why", "")).strip():
            raise InventoryError(f"{TARGETS_FILE}: registry_images[{i}].why is required")
        if img["ref"] in seen:
            raise InventoryError(f"{TARGETS_FILE}: duplicate target {img['ref']}")
        seen.add(img["ref"])
    built = data.get("built_images")
    if not isinstance(built, list) or not built:
        raise InventoryError(f"{TARGETS_FILE}: built_images must be a non-empty list")
    names = set()
    for i, b in enumerate(built):
        if not isinstance(b, dict) or not all(isinstance(b.get(k), str) and b[k] for k in ("name", "context", "dockerfile")):
            raise InventoryError(f"{TARGETS_FILE}: built_images[{i}] needs name, context and dockerfile")
        if b["name"] in names:
            raise InventoryError(f"{TARGETS_FILE}: duplicate built image {b['name']}")
        names.add(b["name"])
    excl = (data.get("reference_scan") or {}).get("exclude")
    if not isinstance(excl, list) or not all(isinstance(e, dict) and e.get("glob") and str(e.get("why", "")).strip()
                                              for e in excl):
        raise InventoryError(f"{TARGETS_FILE}: reference_scan.exclude must list {{glob, why}} entries")
    return data


def _excluded(rel: str, globs: list[str]) -> bool:
    parts = rel.split("/")
    for g in globs:
        if fnmatch.fnmatchcase(rel, g):
            return True
        if g.endswith("/**") and rel.startswith(g[:-2]):
            return True
        if "/" not in g and any(fnmatch.fnmatchcase(p, g) for p in parts[:-1]):
            return True  # a bare directory name excludes that directory anywhere
    return False


def _strings(node: object):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _strings(v)


def _uncommented(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def refs_in_text(text: str, suffix: str) -> set[str]:
    """Image references in one file's text. ``suffix`` is the file suffix (any case)."""
    kind = STRUCTURED.get(suffix.lower())
    try:
        if kind == "json":
            values = list(_strings(json.loads(text)))
        elif kind == "toml":
            values = list(_strings(tomllib.loads(text)))
        elif kind == "yaml":
            import yaml  # PyYAML (requirements-dev.txt); a missing parser is an error, not a skip
            values = [s for doc in yaml.safe_load_all(text) for s in _strings(doc)]
        else:
            values = None
    except ValueError:  # json and toml decode errors are ValueError subclasses
        values = None
    except Exception as exc:  # yaml.YAMLError and friends
        if type(exc).__module__.startswith("yaml"):
            values = None
        else:
            raise
    if values is None:
        if kind is not None:
            return set(REF.findall(text))  # unparseable config: search everything, do not skip
        return set(REF.findall(_uncommented(text)))
    out: set[str] = set()
    for s in values:
        out |= set(REF.findall(_uncommented(s) if "\n" in s else s))
    return out


def _files(root: Path) -> list[str]:
    """Git-tracked files when ``root`` is a checkout (what CI and the images see), otherwise every file but ``.git``."""
    if (root / ".git").exists():
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             check=True, capture_output=True).stdout
        return sorted({f for f in out.decode("utf-8").split("\0") if f})
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if ".git" not in p.relative_to(root).parts)


def discover(root: Path = ROOT, excludes: list[str] | None = None) -> dict[str, set[str]]:
    """{image reference: {repo-relative paths that use it}}."""
    if excludes is None:
        excludes = [e["glob"] for e in load_targets(root)["reference_scan"]["exclude"]]
    found: dict[str, set[str]] = {}
    for rel in _files(root):
        p = root / rel
        if rel == TARGETS_FILE or not p.is_file() or p.is_symlink():
            continue  # the target list itself is not a use of the images it lists
        if _excluded(rel, excludes):
            continue
        raw = p.read_bytes()
        if b"\0" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        for ref in refs_in_text(text, p.suffix):
            found.setdefault(ref, set()).add(rel)
    return found


def dockerfile_bases(text: str) -> list[str]:
    stages: set[str] = set()
    bases = []
    for m in FROM.finditer(_uncommented(text)):
        img = m.group(1)
        line_rest = text[m.end():].split("\n", 1)[0]
        as_m = re.match(r"\s+AS\s+(\S+)", line_rest, re.IGNORECASE)
        if img.lower() not in stages and img != "scratch":
            bases.append(img)
        if as_m:
            stages.add(as_m.group(1).lower())
    return bases


COPY_LINE = re.compile(r"^\s*(?:COPY|ADD)\s+(.+)$", re.IGNORECASE | re.MULTILINE)


def dockerfile_copy_sources(text: str) -> list[str]:
    """Local sources of COPY/ADD (not --from=stage, not URLs): they must exist in the build context."""
    srcs = []
    for m in COPY_LINE.finditer(_uncommented(text)):
        words = m.group(1).split()
        if any(w.lower().startswith("--from") for w in words):
            continue
        words = [w for w in words if not w.startswith("--")]
        if words and words[0].startswith("["):  # JSON form: skip rather than misparse
            continue
        srcs += [w for w in words[:-1] if "://" not in w]
    return srcs


def check(root: Path = ROOT) -> list[str]:
    data = load_targets(root)
    targets = {t["ref"]: t for t in data["registry_images"]}
    used = discover(root, [e["glob"] for e in data["reference_scan"]["exclude"]])
    errors = []
    for ref in sorted(set(used) - set(targets)):
        errors.append(f"missing: {ref} is used by {sorted(used[ref])} but is not in {TARGETS_FILE}")
    for ref in sorted(set(targets) - set(used)):
        errors.append(f"orphan: {ref} is a scan target but no scanned file uses it")
    for ref in sorted(set(targets) & set(used)):
        declared, real = set(targets[ref]["consumers"]), used[ref]
        if declared != real:
            errors.append(f"consumers: {ref} declares {sorted(declared)} but is used by {sorted(real)}")
    for b in data["built_images"]:
        df = root / b["context"] / b["dockerfile"]
        if not df.is_file():
            errors.append(f"built: {b['name']} has no Dockerfile at {df.relative_to(root).as_posix()}")
            continue
        ctx = root / b["context"]
        for src in dockerfile_copy_sources(df.read_text(encoding="utf-8")):
            if not any(ctx.glob(src)):
                errors.append(f"built: {b['name']} copies {src}, which is not in its build context {b['context']}/")
        for base in dockerfile_bases(df.read_text(encoding="utf-8")):
            t = targets.get(base)
            if t is None:
                errors.append(f"built: {b['name']} FROM {base} is not a digest-pinned scan target")
            elif "base" not in t["roles"]:
                errors.append(f"built: {b['name']} FROM {base}, but that target lacks role 'base'")
    for ref, t in targets.items():
        if "base" in t["roles"]:
            dockerfiles = {(Path(b["context"]) / b["dockerfile"]).as_posix() for b in data["built_images"]}
            if not dockerfiles & set(t["consumers"]):
                errors.append(f"roles: {ref} has role 'base' but no built image's Dockerfile consumes it")
    return errors


def main(argv: list[str] | None = None) -> int:
    root = Path(argv[0]) if argv else ROOT
    try:
        errors = check(root)
    except (InventoryError, OSError, json.JSONDecodeError) as exc:
        print(f"image_inventory: invalid input, failing closed: {exc}", file=sys.stderr)
        return 2
    for e in errors:
        print(e, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
