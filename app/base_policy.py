"""Base-image classification for the vulnerability gate (docs/security/VULN_POLICY.md section 3a).

Owner decision 2026-12-16 (binding): a base image stays a scan target with its own SBOM and Grype report, and its
results stay in every report. Its blocking findings are NOT counted in the verdict only when ALL of these are proven
in the same gate run, from the repository itself and the reports of that run (nothing is taken from a declaration):

  (a) it is never run directly: the only files that mention it (by digest ref OR by its repository:tag, with or
      without a docker.io prefix) are Dockerfiles of declared built images, and there only on ``FROM`` lines or in
      ``COPY --from=``. Any other mention (a workflow, a script, Python such as app/toolsmith.py, a restore script, a
      test, compose, a Dockerfile that is not a built image) is a direct use. Markdown counts only on lines that look
      like a command or config (``docker``, ``podman``, ``image:``, ``FROM``, ``services:``), so prose cannot hide a
      ``docker run`` either; its role in scan-targets.json must be exactly ``["base"]``;
  (b) every built image whose Dockerfile builds on it is in this run, bound to its image id (``NAME@sha256:<id>``,
      checked by vuln_gate.bind_image), with 0 blocking and 0 waived findings;
  (c) no package (name, version) of the base's blocking findings is present in any of those final images' SBOMs.

Anything not proven keeps the findings blocking, with the reasons in the summary. No threshold, exception or target
changes here: this only decides whether an already-computed blocking list of a base target is counted.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import image_inventory as ii

MD_COMMAND = re.compile(r"\b(?:docker|podman|nerdctl|kubectl)\b|\bimage:|^\s*FROM\b|\bservices:", re.IGNORECASE)
_REGISTRY_PREFIX = r"(?:(?:docker\.io|index\.docker\.io|registry-1\.docker\.io)/(?:library/)?)?"


def _mention(ref: str) -> re.Pattern:
    """Any mention of the image: its repository[:tag] with or without a digest, with or without a docker.io prefix."""
    repo_tag = ref.split("@", 1)[0]
    return re.compile(r"(?<![\w./-])" + _REGISTRY_PREFIX + re.escape(repo_tag) + r"(?![\w.-]|:[\w])")


def _dockerfile_line_ok(line: str, m: re.Match) -> bool:
    """The mention is the image of a ``FROM`` line or the source of ``COPY/ADD --from=``: a build input."""
    prefix = line[: m.start()].lstrip()
    if re.fullmatch(r"FROM\s+(?:--platform=\S+\s+)?", prefix, re.IGNORECASE):
        return True
    return bool(re.fullmatch(r"(?:COPY|ADD)\s+(?:--\S+\s+)*--from=", prefix, re.IGNORECASE))


def usage(root: Path, ref: str, data: dict | None = None) -> dict:
    """Where ``ref`` is used in the repository at ``root``: {"direct": ["path:line: text"], "dockerfiles": [paths]}."""
    data = data if data is not None else ii.load_targets(root)
    excludes = [e["glob"] for e in data["reference_scan"]["exclude"]]
    built = {(Path(b["context"]) / b["dockerfile"]).as_posix() for b in data["built_images"]}
    rx = _mention(ref)
    direct, dockerfiles = [], set()
    for rel in ii._files(root):
        p = root / rel
        if rel == ii.TARGETS_FILE or not p.is_file() or p.is_symlink() or ii._excluded(rel, excludes):
            continue
        raw = p.read_bytes()
        if b"\0" in raw[:8192]:
            continue
        is_md = rel.lower().endswith((".md", ".markdown"))
        is_df = Path(rel).name == "Dockerfile" or Path(rel).name.startswith("Dockerfile.") or rel.endswith(".Dockerfile")
        for n, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
            if not is_md and line.lstrip().startswith("#"):
                continue  # a comment runs nothing (same rule as app/image_inventory.py)
            for m in rx.finditer(line):
                if is_md and not MD_COMMAND.search(line):
                    continue
                if is_df and rel in built and _dockerfile_line_ok(line, m):
                    dockerfiles.add(rel)
                    continue
                why = "Dockerfile of no declared built image" if is_df and rel not in built else "direct use"
                direct.append(f"{rel}:{n}: {why}: {line.strip()[:160]}")
    return {"direct": sorted(set(direct)), "dockerfiles": sorted(dockerfiles)}


def _final_names(data: dict, dockerfiles: list[str]) -> list[str]:
    return sorted(b["name"] for b in data["built_images"]
                  if (Path(b["context"]) / b["dockerfile"]).as_posix() in set(dockerfiles))


def _bound(name: str, binding: dict | None) -> bool:
    """The digest in ``name`` is the image the SBOM describes, by the same rule as vuln_gate.bind_image: the SBOM's
    imageID (config digest) or one of its repoDigests (with Docker's containerd image store, ``docker image inspect
    .Id`` of a local build is the manifest digest, which Syft records as ``<name>@sha256:...`` in repoDigests)."""
    m = re.fullmatch(r"[^@]+@(sha256:[0-9a-f]{64})", name)
    if not m or not isinstance(binding, dict):
        return False
    ids = {binding.get("imageID")} | {d.rsplit("@", 1)[-1] for d in binding.get("repoDigests") or []
                                      if isinstance(d, str)}
    return m.group(1) in ids


def classify(ref: str, roles: list[str], use: dict, finals: list[str], base_target: dict,
             targets: dict[str, dict], sboms: dict[str, dict]) -> dict:
    """Pure decision for one base target. ``targets``: gate result per target name (with ``blocking``/``waived``);
    ``sboms``: Syft SBOM per target name. Returns {"counted": bool, "reasons": [...], "proof": {...}}."""
    reasons: list[str] = []
    if sorted(roles) != ["base"]:
        reasons.append(f"role {sorted(roles)} is not exactly ['base'] (declared as run directly)")
    reasons += [f"run directly: {d}" for d in use["direct"]]
    if not use["dockerfiles"] or not finals:
        reasons.append("no declared built image is built FROM it")
    proof_finals = []
    affected = {(b["package"], b["version"]) for b in base_target.get("blocking", [])}
    for f in finals:
        hits = [n for n in targets if n.rsplit("@", 1)[0] == f]
        if len(hits) != 1:
            reasons.append(f"final image {f} is not scanned in this run")
            continue
        name = hits[0]
        t = targets[name]
        if not _bound(name, t.get("binding")):
            reasons.append(f"final image {name} is not bound to its image id (digest)")
        if t.get("blocking"):
            reasons.append(f"final image {name} has {len(t['blocking'])} blocking finding(s)")
        if t.get("waived"):
            reasons.append(f"final image {name} is clean only through {len(t['waived'])} exception(s)")
        sbom = sboms.get(name)
        if not isinstance(sbom, dict) or not isinstance(sbom.get("artifacts"), list):
            reasons.append(f"final image {name}: no SBOM in this run")
            continue
        present = {(a.get("name"), a.get("version")) for a in sbom["artifacts"] if isinstance(a, dict)}
        still = sorted(affected & present)
        if still:
            reasons.append(f"final image {name} still contains affected package(s) "
                           + ", ".join(f"{p} {v}" for p, v in still[:5]) + (" ..." if len(still) > 5 else ""))
        proof_finals.append({"name": name, "blocking": len(t.get("blocking") or []),
                             "waived": len(t.get("waived") or []), "affected_present": len(still)})
    proof = {"dockerfiles": use["dockerfiles"], "finals": proof_finals, "affected_packages": len(affected)}
    return {"counted": bool(reasons), "reasons": reasons, "proof": proof}


def apply(summary: dict, root: Path, sboms: dict[str, dict]) -> dict:
    """Classify every registry target of ``root``'s scan-targets.json in ``summary`` (vuln_gate.evaluate output with
    bindings) and recompute the verdict. Every target stays in the summary with its blocking list."""
    data = ii.load_targets(root)
    errors = ii.check(root)
    if errors:  # consumers/roles must be exact before anything is classified
        raise ValueError("image inventory is not clean: " + "; ".join(errors[:3]))
    by_name = {t["name"]: t for t in summary["targets"]}
    for reg in data["registry_images"]:
        t = by_name.get(reg["ref"])
        if t is None:
            raise ValueError(f"base policy: target {reg['ref']} is not in this run")
        if "base" not in reg["roles"]:
            t["classification"] = {"role": "runtime", "counted": True, "reasons": ["not a base image"]}
            continue
        use = usage(root, reg["ref"], data)
        finals = _final_names(data, use["dockerfiles"])
        c = classify(reg["ref"], reg["roles"], use, finals, t, by_name, sboms)
        t["classification"] = {"role": "build-only base" if not c["counted"] else "base, run directly or unproven",
                               **c}
    total = 0
    for t in summary["targets"]:
        counted = (t.get("classification") or {}).get("counted", True)
        t["counted"] = counted
        if counted:
            total += len(t["blocking"])
    summary["blocking_total"] = total
    summary["blocking_uncounted_base"] = sum(len(t["blocking"]) for t in summary["targets"] if not t["counted"])
    summary["pass"] = total == 0
    summary["base_policy"] = "docs/security/VULN_POLICY.md section 3a"
    return summary
