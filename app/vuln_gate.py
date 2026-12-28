"""Deterministic vulnerability gate (docs/security/VULN_POLICY.md).

Input: one or more Grype JSON reports (``grype -o json``) and the exceptions file
``security/vuln-exceptions.json``. Output: a redacted summary (JSON) and an exit code.
No model is consulted anywhere: the verdict is a pure function of the reports, the
exceptions file and the evaluation date.

Policy (VULN_POLICY.md section 2):
  * Critical blocks on every target, fixed or not.
  * High blocks on ``source`` targets (the project's own dependencies: requirements,
    package-lock) whether a fix exists or not, and on ``image`` targets when the
    scanner reports a fix (``fix.state == "fixed"``).
  * High without a fix in an upstream image, Medium, Low, Negligible and Unknown are
    reported (counts) and never block.
  * A blocking finding is waived only by an ACTIVE exception (docs/readiness/BASELINE.md finding 5.8). Every field
    is mandatory and exact: id, package, version, and target = the full scan-target name (an image with its
    ``@sha256:`` digest, or ``source``); there is no wildcard, no "all images", no missing version. It also needs a
    scope (environments), a reason, compensating controls, an owner, an approver from
    ``security/vuln-approvers.json``, an approval reference ``owner/repo#N``, created <= review_by <= expires,
    created <= today <= expires, today <= review_by, and expires - created <= 90 days. Anything else is inactive and
    the finding blocks. The approval is a reviewed pull request (CODEOWNERS); it is not cryptographically signed.

Image binding (docs/readiness/BASELINE.md finding 5.1): an image target is given as
``--image NAME=SBOM.syft.json=REPORT.grype.json[=DIRECT.grype.json]``. The verdict is taken from the report of the
SBOM, and the gate refuses (exit 2) unless the SBOM is a Syft image SBOM whose digest is the one in NAME (registry
images: ``repoDigests``; images built here, ``NAME=<name>@sha256:<image id>``: ``imageID``), the report describes the
same image (same imageID, manifestDigest and repoDigests) and every matched package is one of the SBOM's packages.
An optional direct scan of the same image must find nothing the SBOM report missed. With
``--require-targets security/scan-targets.json`` every registry image and every built image listed there must be
given exactly once, and nothing else.

Binaries Syft cannot catalog (syft#5600: the ``chrome-binary`` classifier is blind to Chrome >= 153, so a Playwright
image looks clean; gawk built from the GNU release is in no package database): the gate lists every file in the SBOM
whose path is a known binary (``UNCATALOGED_BINARIES``) and that no SBOM package claims, with every CPE it is known
under (gawk: ``gnu:gawk`` and ``fossies:gawk``). Each CPE of each such file must be covered by
``--component NAME=PATH=EVIDENCE.json=REPORT.grype.json``. EVIDENCE (``agos.component-evidence/v1``) is read from
that very image in CI: its ``imageID``, the binary's ``path`` and ``sha256``, and the raw ``version_output`` of
``<binary> --version``. The gate binds it: imageID must name the SBOM's image (its config, manifest or repo digest), sha256 must be the SBOM's digest of that file
(Syft run with ``SYFT_FILE_METADATA_SELECTION=all``), the version is parsed by the gate itself from version_output,
and REPORT must be the Grype scan of exactly ``cpe:2.3:a:<vendor>:<product>:<that version>``. Its findings count for
the image like any other. Any mismatch (another image, another file, another version, another product), a gap
without a component or a component for a path that is not a gap: exit 2. Each CPE also needs
``--canary NAME=VENDOR:PRODUCT=REPORT.grype.json``: the scan of its ``KNOWN_VULNERABLE`` version in the same DB, which
must match at least one CVE; otherwise a clean component scan could only mean the CPE matches nothing (exit 2).

Scanner provenance (``--scanner-version V --scanner-db DB_STATUS.json``, required): every Grype report (source, SBOM,
direct, component) must carry Grype's own ``descriptor``: name ``grype``, version V, a valid DB whose schemaVersion,
built and from (URL with the DB checksum) are those of ``grype db status -o json`` taken in the same job, and a
configuration that filters nothing: only-fixed and only-notfixed false, ignore-wontfix empty, no exclude, no VEX
document, and ignore rules identical to Grype V's built-in defaults (pinned by hash in ``GRYPE_DEFAULT_IGNORE``).
The summary records this receipt. It shows the reports are consistent with one pinned scanner and one DB in that
job; it is not a signature: whoever can write files in the job could forge them.

Exit codes: 0 = pass, 1 = blocking findings, 2 = invalid input (fail closed).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path

SEVERITIES = ("Critical", "High", "Medium", "Low", "Negligible", "Unknown")
MAX_EXCEPTION_DAYS = 90
TARGET_KINDS = ("source", "image")
REQUIRED_EXC_FIELDS = ("id", "package", "version", "target", "scope", "reason", "compensating_controls", "owner",
                       "created", "review_by", "expires", "approved_by", "approval_ref")
SCOPES = frozenset({"ci", "staging", "production"})
APPROVAL_REF = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+#[1-9][0-9]*")
IMAGE_TARGET = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")


# (path regex, ((CPE vendor, CPE product), ...)): binaries that Syft leaves uncataloged. Every CPE of a binary is
# scanned: NVD records gawk's CVEs under two vendors (CVE-2023-4156 under gnu:gawk, CVE-2026-40467/-40468/-40469/
# -40553 under fossies:gawk), so scanning one of them would miss the others.
GAWK_CPES = (("gnu", "gawk"), ("fossies", "gawk"))
UNCATALOGED_BINARIES = (
    (re.compile(r"/chrome-linux(?:64)?/chrome$"), (("google", "chrome"),)),
    (re.compile(r"/chrome-headless-shell-linux(?:64)?/chrome-headless-shell$"), (("google", "chrome"),)),
    # gawk built from the GNU release (agos-sandbox): no package database records it
    (re.compile(r"/bin/gawk(?:-[0-9]+(?:\.[0-9]+)*)?$"), GAWK_CPES),
)
_GAWK_VERSION = re.compile(r"GNU Awk ([0-9]+\.[0-9]+\.[0-9]+), API [0-9]+\.[0-9]+[^\n]*(?:\n.*)?", re.S)
# (vendor, product): the only accepted shape of ``<binary> --version``, which the gate parses itself.
VERSION_OUTPUT = {
    ("google", "chrome"): re.compile(r"(?:Google Chrome for Testing|Google Chrome|Chromium|HeadlessChrome) "
                                     r"([0-9]+(?:\.[0-9]+){3})"),
    ("gnu", "gawk"): _GAWK_VERSION,
    ("fossies", "gawk"): _GAWK_VERSION,
}
# (vendor, product): a version with known CVEs under exactly that CPE in the pinned Grype DB. Each image with a gap
# of that CPE needs a ``--canary`` scan of it with at least one match: a CPE that matches nothing (wrong vendor,
# renamed product, empty DB) would make every component scan of it vacuously clean.
KNOWN_VULNERABLE = {
    ("google", "chrome"): "100.0.4896.60",
    ("gnu", "gawk"): "5.1.0",          # CVE-2023-4156 (fixed in 5.1.1)
    ("fossies", "gawk"): "5.4.0",      # CVE-2026-40467/-40468/-40469/-40553 (fixed in 5.4.1)
}
EVIDENCE_SCHEMA = "agos.component-evidence/v1"
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
COMPONENT_CPE = re.compile(r"cpe:2\.3:a:([a-z0-9_-]+):([a-z0-9_-]+):([0-9]+(?:\.[0-9]+){1,3}):\*:\*:\*:\*:\*:\*:\*")


# Grype's built-in ignore rules (kernel headers matched through their upstream source), sha256 of the canonical JSON
# (sort_keys, separators=(",", ":")) of descriptor.configuration.ignore. Measured on 33 reports of 0.122.1 (image,
# directory and cpe sources); tests/fixtures/grype_0.122.1_default_ignore.json is that list. A new scanner version
# needs a new, measured entry: an unknown version fails closed.
GRYPE_DEFAULT_IGNORE = {"0.122.1": "de91806bbc574052d009c46ef8fcbe768232385cd2639ae9853cb6f73692d1d5"}
DB_STATUS_FIELDS = ("schemaVersion", "built", "from")


class GateInputError(ValueError):
    """Malformed report or exceptions file: the gate fails closed (exit 2)."""


def _date(value: object, field: str) -> dt.date:
    if not isinstance(value, str):
        raise GateInputError(f"exception field {field!r} must be an ISO date string")
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise GateInputError(f"exception field {field!r} is not an ISO date: {value!r}") from exc


def load_approvers(path: Path) -> frozenset[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    approvers = data.get("approvers") if isinstance(data, dict) else None
    if not isinstance(approvers, list) or not all(isinstance(a, str) and a for a in approvers):
        raise GateInputError(f"{path}: 'approvers' must be a list of non-empty GitHub logins")
    # Separation of duties: the execution / automation accounts are named explicitly and may never approve.
    never = data.get("never_approve")
    if not isinstance(never, list) or not never or not all(isinstance(a, str) and a for a in never):
        raise GateInputError(f"{path}: 'never_approve' must be a non-empty list of the execution/automation logins")
    norm = lambda xs: {a.strip().lower() for a in xs}  # GitHub logins are case-insensitive  # noqa: E731
    both = sorted(norm(approvers) & norm(never))
    if both:
        raise GateInputError(f"{path}: {both} cannot approve exceptions (listed in never_approve)")
    return frozenset(approvers)


def validate_exception(exc: object, where: str) -> None:
    """Structural check of one exception; malformed input is a GateInputError (exit 2, fail closed)."""
    if not isinstance(exc, dict):
        raise GateInputError(f"{where} is not an object")
    missing = [f for f in REQUIRED_EXC_FIELDS if f not in exc]
    if missing:
        raise GateInputError(f"{where} lacks {missing}")
    for f in ("created", "review_by", "expires"):
        _date(exc[f], f)
    for f in ("id", "package", "version", "reason", "compensating_controls", "owner", "approved_by",
              "approval_ref"):
        if not isinstance(exc[f], str):
            raise GateInputError(f"{where} field {f!r} must be a string")
    t = exc["target"]
    if not isinstance(t, str) or not (t == "source" or IMAGE_TARGET.fullmatch(t)):
        raise GateInputError(f"{where} target must be 'source' or one image with its @sha256: "
                             f"digest, got {t!r} (a blanket exception is not allowed)")
    sc = exc["scope"]
    if not isinstance(sc, list) or not sc or not set(sc) <= SCOPES or len(set(sc)) != len(sc):
        raise GateInputError(f"{where} scope must be a non-empty list from {sorted(SCOPES)}")


def load_exceptions(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("exceptions"), list):
        raise GateInputError(f"{path}: expected an object with an 'exceptions' list")
    out = []
    for i, exc in enumerate(data["exceptions"]):
        validate_exception(exc, f"{path}: exception #{i}")
        out.append(exc)
    return out


def exception_status(exc: dict, approvers: frozenset[str], today: dt.date) -> str:
    """'active' or the reason it is inactive. Only 'active' waives a finding."""
    created, expires = _date(exc["created"], "created"), _date(exc["expires"], "expires")
    review_by = _date(exc["review_by"], "review_by")
    for f in ("id", "package", "version"):
        if not str(exc.get(f, "")).strip():
            return f"no-{f}"
    if not str(exc.get("reason", "")).strip():
        return "no-reason"
    if not str(exc.get("compensating_controls", "")).strip():
        return "no-compensating-controls"
    if not str(exc.get("owner", "")).strip():
        return "no-owner"
    if exc.get("approved_by") not in approvers:
        return "not-approved"
    if not str(exc.get("approval_ref", "")).strip():
        return "no-approval-ref"
    if not APPROVAL_REF.fullmatch(str(exc["approval_ref"])):
        return "bad-approval-ref"
    if expires < created:
        return "expires-before-created"
    if (expires - created).days > MAX_EXCEPTION_DAYS:
        return "longer-than-90-days"
    if not created <= review_by <= expires:
        return "review-outside-validity"
    if today < created:
        return "not-yet-valid"
    if today > expires:
        return "expired"
    if today > review_by:
        return "review-overdue"
    return "active"


def _findings(report: dict) -> list[dict]:
    matches = report.get("matches")
    if not isinstance(matches, list):
        raise GateInputError("a Grype report must have a 'matches' list (use grype -o json)")
    out = []
    for m in matches:
        try:
            v, a = m["vulnerability"], m["artifact"]
            sev = v.get("severity") or "Unknown"
            out.append({
                "id": v["id"],
                "severity": sev if sev in SEVERITIES else "Unknown",
                "package": a["name"],
                "version": a.get("version", ""),
                "type": a.get("type", ""),
                "fix_state": (v.get("fix") or {}).get("state", "unknown"),
                "fix_versions": list((v.get("fix") or {}).get("versions") or []),
            })
        except (KeyError, TypeError, AttributeError) as exc:
            raise GateInputError(f"malformed Grype match: {exc!r}") from exc
    return out


def blocks(finding: dict, kind: str) -> bool:
    if finding["severity"] == "Critical":
        return True
    if finding["severity"] == "High":
        return kind == "source" or finding["fix_state"] == "fixed"
    return False


def _matches(exc: dict, f: dict, target_name: str, kind: str, scope: str) -> bool:
    """Exact match only: id, package, version, the full target name (image digest included) and the scope."""
    if exc["id"] != f["id"] or exc["package"] != f["package"] or exc["version"] != f["version"]:
        return False
    if scope not in exc["scope"]:
        return False
    if kind == "source":
        return exc["target"] == "source"
    return exc["target"] == target_name

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _image_meta(doc: dict, what: str) -> dict:
    src = doc.get("source") if isinstance(doc, dict) else None
    if not isinstance(src, dict) or src.get("type") != "image":
        raise GateInputError(f"{what}: not an image document (source.type must be 'image')")
    meta = src.get("metadata") if "metadata" in src else src.get("target")
    if not isinstance(meta, dict):
        raise GateInputError(f"{what}: image metadata missing")
    out = {"imageID": meta.get("imageID"), "manifestDigest": meta.get("manifestDigest"),
           "repoDigests": sorted(meta.get("repoDigests") or [])}
    if not (isinstance(out["imageID"], str) and DIGEST.fullmatch(out["imageID"])):
        raise GateInputError(f"{what}: imageID is not a sha256 digest")
    return out


def bind_image(name: str, sbom: dict, report: dict, direct: dict | None = None) -> dict:
    """Prove that ``report`` is the scan of ``sbom`` and that both describe the image ``name``. Returns the binding."""
    if "@sha256:" not in name or not DIGEST.fullmatch(name.rsplit("@", 1)[1]):
        raise GateInputError(f"image target {name!r} must end in @sha256:<64 hex>")
    want = name.rsplit("@", 1)[1]
    smeta = _image_meta(sbom, f"SBOM of {name}")
    if not isinstance(sbom.get("artifacts"), list) or "schema" not in sbom:
        raise GateInputError(f"SBOM of {name}: not a Syft JSON SBOM (artifacts, schema)")
    by_repo = {d.rsplit("@", 1)[-1] for d in smeta["repoDigests"]}
    if want != smeta["imageID"] and want not in by_repo:
        raise GateInputError(f"SBOM of {name}: digest mismatch (SBOM imageID {smeta['imageID']}, "
                             f"repoDigests {smeta['repoDigests']})")
    rmeta = _image_meta(report, f"report of {name}")
    if rmeta != smeta:
        raise GateInputError(f"report of {name}: describes another image than its SBOM ({rmeta} != {smeta})")
    ids = {a.get("id") for a in sbom["artifacts"] if isinstance(a, dict)}
    for m in report.get("matches") or []:
        aid = (m.get("artifact") or {}).get("id") if isinstance(m, dict) else None
        if aid not in ids:
            raise GateInputError(f"report of {name}: matched package {aid!r} is not in the SBOM")
    if direct is not None:
        dmeta = _image_meta(direct, f"direct scan of {name}")
        if dmeta["imageID"] != smeta["imageID"]:
            raise GateInputError(f"direct scan of {name}: another image ({dmeta['imageID']})")
        key = lambda f: (f["id"], f["package"], f["version"])
        missed = {key(f) for f in _findings(direct)} - {key(f) for f in _findings(report)}
        if missed:
            raise GateInputError(f"direct scan of {name} found {len(missed)} finding(s) the SBOM scan missed, "
                                 f"e.g. {sorted(missed)[:3]}: the SBOM is incomplete")
    return {"imageID": smeta["imageID"], "manifestDigest": smeta["manifestDigest"],
            "repoDigests": smeta["repoDigests"]}


def binary_gaps(name: str, sbom: dict) -> dict[str, tuple[tuple[str, str], ...]]:
    """{path: ((vendor, product), ...)} of known binaries in the SBOM's files that no SBOM package claims."""
    files = sbom.get("files")
    if not isinstance(files, list) or not files:
        raise GateInputError(f"SBOM of {name}: no file list, so uncataloged binaries cannot be ruled out")
    claimed = {loc.get("path") for a in sbom.get("artifacts") or [] if isinstance(a, dict)
               for loc in a.get("locations") or [] if isinstance(loc, dict)}
    gaps = {}
    for f in files:
        path = ((f or {}).get("location") or {}).get("path") if isinstance(f, dict) else None
        if not isinstance(path, str) or path in claimed:
            continue
        # a symbolic link (/usr/bin/gawk -> /usr/local/bin/gawk) has no bytes of its own; its target is a file here
        if ((f.get("metadata") or {}).get("type") if isinstance(f.get("metadata"), dict) else None) == "SymbolicLink":
            continue
        for rx, cpes in UNCATALOGED_BINARIES:
            if rx.search(path):
                gaps[path] = cpes
    return gaps


def load_scanner(version: str, db_status: dict) -> dict:
    """The expected scanner: Grype ``version`` (with a pinned default ignore list) and its ``grype db status``."""
    if version not in GRYPE_DEFAULT_IGNORE:
        raise GateInputError(f"--scanner-version {version!r}: no measured default ignore list for this Grype version")
    if not isinstance(db_status, dict) or db_status.get("valid") is not True:
        raise GateInputError("--scanner-db: not a valid 'grype db status -o json'")
    db = {k: db_status.get(k) for k in DB_STATUS_FIELDS}
    if not all(isinstance(v, str) and v for v in db.values()):
        raise GateInputError(f"--scanner-db: missing {[k for k, v in db.items() if not v]}")
    return {"name": "grype", "version": version, "db": db, "default_ignore_sha256": GRYPE_DEFAULT_IGNORE[version]}


def _canon_sha256(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_scanner(report: dict, what: str, scanner: dict) -> dict:
    """Refuse a report that is not Grype's own output from the expected scanner, DB and an unfiltered configuration.
    Returns the per-report receipt (what was scanned)."""
    de = report.get("descriptor") if isinstance(report, dict) else None
    if not isinstance(de, dict) or de.get("name") != "grype":
        raise GateInputError(f"{what}: no Grype descriptor: not a Grype report")
    if de.get("version") != scanner["version"]:
        raise GateInputError(f"{what}: made by Grype {de.get('version')!r}, the pinned scanner is {scanner['version']}")
    st = ((de.get("db") or {}).get("status")) if isinstance(de.get("db"), dict) else None
    if not isinstance(st, dict) or st.get("valid") is not True:
        raise GateInputError(f"{what}: the report's vulnerability DB is not marked valid")
    for k in DB_STATUS_FIELDS:
        if st.get(k) != scanner["db"][k]:
            raise GateInputError(f"{what}: DB {k} {st.get(k)!r} is not the job's DB ({scanner['db'][k]!r})")
    cfg = de.get("configuration")
    if not isinstance(cfg, dict):
        raise GateInputError(f"{what}: Grype configuration missing")
    for k, want in (("only-fixed", False), ("only-notfixed", False), ("ignore-wontfix", ""),
                    ("exclude", []), ("vex-documents", []), ("vex-add", [])):
        if cfg.get(k) != want:
            raise GateInputError(f"{what}: Grype ran with {k}={cfg.get(k)!r}: findings may be filtered")
    if _canon_sha256(cfg.get("ignore")) != scanner["default_ignore_sha256"]:
        raise GateInputError(f"{what}: Grype ignore rules differ from its built-in defaults: findings may be filtered")
    src = report.get("source") if isinstance(report.get("source"), dict) else {}
    return {"source_type": src.get("type"), "source_target": src.get("target") if src.get("type") == "cpe" else None,
            "grype_timestamp": de.get("timestamp")}


def sbom_file_sha256(sbom: dict, path: str) -> str | None:
    """The SBOM's sha256 of the regular file ``path`` (Syft records it with SYFT_FILE_METADATA_SELECTION=all)."""
    for f in sbom.get("files") or []:
        if isinstance(f, dict) and ((f.get("location") or {}).get("path") == path):
            for d in f.get("digests") or []:
                if isinstance(d, dict) and d.get("algorithm") == "sha256" and isinstance(d.get("value"), str):
                    return d["value"]
    return None


def image_identities(binding: dict) -> frozenset[str]:
    """Digests that name the image of a binding: its config digest (imageID), its manifest digest and its repo digests.
    Docker reports the index digest for a container of a registry image pulled by digest, Syft the config digest."""
    ids = {binding.get("imageID"), binding.get("manifestDigest")}
    ids |= {d.rsplit("@", 1)[-1] for d in binding.get("repoDigests") or []}
    return frozenset(i for i in ids if isinstance(i, str) and DIGEST.fullmatch(i))


def parse_version(vendor: str, product: str, out) -> str | None:
    """The version in ``<binary> --version`` output, parsed by the gate itself; None if it is not that product's."""
    rx = VERSION_OUTPUT.get((vendor, product))
    vm = rx.fullmatch(out.strip()) if rx is not None and isinstance(out, str) else None
    return vm.group(1) if vm else None


def check_canary(name: str, vendor: str, product: str, report: dict) -> dict:
    """``report`` must be the Grype scan of ``KNOWN_VULNERABLE`` of that CPE, with at least one match."""
    where = f"--canary {name}={vendor}:{product}"
    known = KNOWN_VULNERABLE.get((vendor, product))
    if known is None:
        raise GateInputError(f"{where}: no known vulnerable version for this CPE")
    src = report.get("source") if isinstance(report, dict) else None
    cpe = src.get("target") if isinstance(src, dict) and src.get("type") == "cpe" else None
    want = f"cpe:2.3:a:{vendor}:{product}:{known}:*:*:*:*:*:*:*"
    if cpe != want:
        raise GateInputError(f"{where}: report is of {cpe!r}, the canary is {want}")
    ids = sorted({f["id"] for f in _findings(report)})
    if not ids:
        raise GateInputError(f"{where}: {want} matches nothing in this DB: the CPE mapping is dead and every component "
                             "scan of it would be vacuously clean")
    return {"cpe": want, "matches": ids}


def bind_component(name: str, path: str, gaps: dict[str, tuple[tuple[str, str], ...]], evidence: dict, report: dict,
                   image_ids: frozenset[str], file_sha256: str | None) -> dict:
    """Bind ``evidence`` (read from the image) and ``report`` (Grype scan of a CPE) to the uncataloged binary ``path``
    of the image named by ``image_ids`` (``image_identities`` of its SBOM binding) whose SBOM records
    ``file_sha256`` for that path. Returns the component record."""
    where = f"--component {name}={path}"
    if path not in gaps:
        raise GateInputError(f"{where}: not an uncataloged binary of that image's SBOM")
    src = report.get("source") if isinstance(report, dict) else None
    cpe = src.get("target") if isinstance(src, dict) and src.get("type") == "cpe" else None
    m = COMPONENT_CPE.fullmatch(cpe) if isinstance(cpe, str) else None
    if m is None:
        raise GateInputError(f"{where}: report is not a Grype scan of a versioned CPE ({cpe!r})")
    if (m.group(1), m.group(2)) not in gaps[path]:
        raise GateInputError(f"{where}: CPE {cpe} is not one of {[':'.join(c) for c in gaps[path]]}")
    vendor, product = m.group(1), m.group(2)
    if not isinstance(evidence, dict) or evidence.get("schema") != EVIDENCE_SCHEMA:
        raise GateInputError(f"{where}: evidence is not {EVIDENCE_SCHEMA}")
    if evidence.get("imageID") not in image_ids:
        raise GateInputError(f"{where}: evidence was read from image {evidence.get('imageID')!r}, the SBOM is of "
                             f"{sorted(image_ids)}")
    if evidence.get("path") != path:
        raise GateInputError(f"{where}: evidence is of another file ({evidence.get('path')!r})")
    digest = evidence.get("sha256")
    if not (isinstance(digest, str) and SHA256_HEX.fullmatch(digest)):
        raise GateInputError(f"{where}: evidence sha256 is not 64 hex")
    if file_sha256 is None:
        raise GateInputError(f"{where}: the SBOM records no sha256 for this file (run Syft with "
                             "SYFT_FILE_METADATA_SELECTION=all), so the evidence cannot be bound to the image")
    if digest != file_sha256:
        raise GateInputError(f"{where}: evidence sha256 {digest} is not the SBOM's {file_sha256}: another binary")
    out = evidence.get("version_output")
    version = parse_version(vendor, product, out)
    if version is None:
        raise GateInputError(f"{where}: version_output {out!r} is not a {vendor}:{product} version line")
    if m.group(3) != version:
        raise GateInputError(f"{where}: CPE version {m.group(3)} is not the binary's version {version}")
    _findings(report)
    return {"path": path, "vendor": vendor, "product": product, "cpe": cpe, "version": version, "sha256": digest,
            "imageID": evidence["imageID"]}


def required_targets(path: Path) -> tuple[set[str], set[str]]:
    """(registry image refs, built image names) from security/scan-targets.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        regs = {t["ref"] for t in data["registry_images"]}
        built = {b["name"] for b in data["built_images"]}
    except (KeyError, TypeError) as exc:
        raise GateInputError(f"{path}: malformed scan targets ({exc!r})") from exc
    if not regs or not built:
        raise GateInputError(f"{path}: no targets")
    return regs, built


def check_coverage(names: list[str], regs: set[str], built: set[str]) -> None:
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise GateInputError(f"image targets given twice: {dup}")
    given_regs = {n for n in names if n in regs}
    given_built = {n.rsplit("@", 1)[0] for n in names if n not in regs}
    if regs - given_regs:
        raise GateInputError(f"scan targets not scanned: {sorted(regs - given_regs)}")
    if built - given_built:
        raise GateInputError(f"built images not scanned: {sorted(built - given_built)}")
    if given_built - built:
        raise GateInputError(f"image targets not declared in scan-targets.json: {sorted(given_built - built)}")


def evaluate(targets: list[tuple[str, str, dict]], exceptions: list[dict], approvers: frozenset[str],
             today: dt.date, scope: str = "ci") -> dict:
    """targets: (name, kind, grype_report). Returns the redacted summary; summary['pass'] is the verdict."""
    if scope not in SCOPES:
        raise GateInputError(f"scope must be one of {sorted(SCOPES)}, got {scope!r}")
    for i, e in enumerate(exceptions):
        validate_exception(e, f"exception #{i}")
    statuses = [exception_status(e, approvers, today) for e in exceptions]
    used: set[int] = set()
    result_targets = []
    total_blocking = 0
    for name, kind, report in targets:
        if kind not in TARGET_KINDS:
            raise GateInputError(f"target kind must be one of {TARGET_KINDS}, got {kind!r}")
        findings = _findings(report)
        counts = {s: 0 for s in SEVERITIES}
        blocking, waived = [], []
        seen: set[tuple[str, str, str]] = set()
        for f in findings:
            key = (f["id"], f["package"], f["version"])
            if key in seen:  # the same vuln reported twice for one package (several locations)
                continue
            seen.add(key)
            counts[f["severity"]] += 1
            if not blocks(f, kind):
                continue
            hit = next((i for i, e in enumerate(exceptions)
                        if statuses[i] == "active" and _matches(e, f, name, kind, scope)), None)
            entry = {k: f[k] for k in ("id", "severity", "package", "version", "fix_state", "fix_versions")}
            if hit is None:
                blocking.append(entry)
            else:
                used.add(hit)
                waived.append({**entry, "exception": exceptions[hit]["approval_ref"],
                               "expires": exceptions[hit]["expires"]})
        blocking.sort(key=lambda e: (SEVERITIES.index(e["severity"]), e["package"], e["id"]))
        total_blocking += len(blocking)
        db = ((report.get("descriptor") or {}).get("db") or {})
        result_targets.append({
            "name": name, "kind": kind, "counts": counts,
            "blocking": blocking, "waived": waived,
            "scanner": {"name": (report.get("descriptor") or {}).get("name", "grype"),
                        "version": (report.get("descriptor") or {}).get("version", "UNVERIFIED"),
                        "db_built": (db.get("status") or {}).get("built") or db.get("built") or "UNVERIFIED"},
        })
    return {
        "policy": "docs/security/VULN_POLICY.md",
        "evaluated_on": today.isoformat(),
        "scope": scope,
        "pass": total_blocking == 0,
        "blocking_total": total_blocking,
        "targets": result_targets,
        "exceptions": [{"approval_ref": e["approval_ref"], "id": e["id"], "package": e["package"],
                        "status": statuses[i], "used": i in used} for i, e in enumerate(exceptions)],
    }


def render_markdown(summary: dict) -> str:
    # report 7, H-7: a bare PASS read as «the images are safe» while 62 High with no fix were in one of them. The
    # verdict says what it measures, and the unfixed High and Critical findings are counted next to it.
    unfixed = sum(max(0, t["counts"].get("High", 0) + t["counts"].get("Critical", 0) - len(t["blocking"]) - len(t["waived"]))
                  for t in summary["targets"] if t.get("counted", True))
    verdict = ("PASS (no fixable High, no Critical without a dated exception; unfixed findings below are not blocking)"
               if summary["pass"] else "FAIL")
    lines = [f"## Vulnerability gate: {verdict}",
             f"policy `{summary['policy']}`, evaluated {summary['evaluated_on']}, "
             f"blocking findings: **{summary['blocking_total']}**, High or Critical with no fix published "
             f"(reported, not blocking): **{unfixed}**", "",
             "| target | kind | Critical | High | Medium | Low | blocking | waived | counted |",
             "|---|---|---|---|---|---|---|---|---|"]
    for t in summary["targets"]:
        c = t["counts"]
        counted = "yes" if t.get("counted", True) else "**no: build-only base (section 3a)**"
        lines.append(f"| `{t['name']}` | {t['kind']} | {c['Critical']} | {c['High']} | {c['Medium']} | {c['Low']} "
                     f"| {len(t['blocking'])} | {len(t['waived'])} | {counted} |")
    if "base_policy" in summary:
        lines += ["", f"### base images ({summary['base_policy']}), uncounted blocking: "
                      f"{summary['blocking_uncounted_base']}"]
        for t in summary["targets"]:
            cl = t.get("classification") or {}
            if cl.get("role", "runtime") == "runtime":
                continue
            lines.append(f"- `{t['name']}`: {cl['role']}; counted: {'yes' if cl['counted'] else 'no'}")
            lines += [f"  - {r}" for r in cl["reasons"][:20]]
            lines += [f"  - final `{f['name']}`: blocking {f['blocking']}, waived {f['waived']}, affected packages "
                      f"present {f['affected_present']}" for f in cl["proof"]["finals"]]
    for t in summary["targets"]:
        if t["blocking"]:
            tag = "" if t.get("counted", True) else " (NOT counted: build-only base, still reported)"
            lines += ["", f"### blocking in `{t['name']}`{tag}"]
            for b in t["blocking"][:50]:
                fix = ",".join(b["fix_versions"]) or b["fix_state"]
                lines.append(f"- {b['severity']} {b['id']} {b['package']} {b['version']} (fix: {fix})")
            if len(t["blocking"]) > 50:
                lines.append(f"- ... {len(t['blocking']) - 50} more (full report in the private evidence repository)")
    return "\n".join(lines) + "\n"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.vuln_gate", description=__doc__.splitlines()[0])
    p.add_argument("--target", action="append", default=[], metavar="NAME=source=REPORT.json",
                   help="a Grype JSON report of the source SBOM (repeatable); images must use --image")
    p.add_argument("--image", action="append", default=[], metavar="NAME@sha256:D=SBOM.json=REPORT.json[=DIRECT.json]",
                   help="an image: its Syft JSON SBOM, the Grype report of that SBOM, optionally a direct scan")
    p.add_argument("--component", action="append", default=[], metavar="NAME@sha256:D=PATH=EVIDENCE.json=REPORT.json",
                   help="evidence read from image NAME for a binary Syft did not catalog, and the Grype "
                        "report of its CPE (repeatable)")
    p.add_argument("--canary", action="append", default=[], metavar="NAME@sha256:D=VENDOR:PRODUCT=REPORT.json",
                   help="Grype report of the known vulnerable version of a CPE (KNOWN_VULNERABLE) that image NAME has "
                        "a gap of: it must match at least one CVE")
    p.add_argument("--print-gaps", type=Path, metavar="SBOM.json",
                   help="print 'PATH VENDOR PRODUCT CANARY_VERSION' for each CPE of each uncataloged binary in this "
                        "SBOM, then exit")
    p.add_argument("--parse-version", nargs=2, metavar=("VENDOR:PRODUCT", "EVIDENCE.json"),
                   help="print the version the gate parses from the evidence's version_output, then exit (2 if none)")
    p.add_argument("--require-targets", type=Path, help="security/scan-targets.json: every target must be given")
    p.add_argument("--base-policy", type=Path, metavar="REPO_ROOT",
                   help="apply the base-image classification (VULN_POLICY.md section 3a, app/base_policy.py) using the "
                        "repository at REPO_ROOT; needs --require-targets. Without it every blocking finding counts")
    p.add_argument("--scanner-version", help="pinned Grype version every report must come from (required)")
    p.add_argument("--scanner-db", type=Path, metavar="DB_STATUS.json",
                   help="'grype db status -o json' of the DB used in this job (required)")
    p.add_argument("--exceptions", type=Path, default=Path("security/vuln-exceptions.json"))
    p.add_argument("--approvers", type=Path, default=Path("security/vuln-approvers.json"))
    p.add_argument("--scope", default="ci", choices=sorted(SCOPES), help="environment the verdict is for")
    p.add_argument("--today", help="ISO date to evaluate expiry against (default: today, UTC)")
    p.add_argument("--summary-json", type=Path)
    p.add_argument("--summary-md", type=Path)
    p.add_argument("--commit", default="", help="commit SHA the reports belong to (recorded in the summary)")
    args = p.parse_args(argv)
    if args.print_gaps:
        try:
            gaps = binary_gaps(str(args.print_gaps), json.loads(args.print_gaps.read_text(encoding="utf-8")))
        except (GateInputError, OSError, json.JSONDecodeError) as exc:
            print(f"vuln_gate: invalid input, failing closed: {exc}", file=sys.stderr)
            return 2
        for path, cpes in sorted(gaps.items()):
            if " " in path:
                print(f"vuln_gate: path with a space cannot be listed safely: {path!r}", file=sys.stderr)
                return 2
            for vendor, product in cpes:
                print(path, vendor, product, KNOWN_VULNERABLE[(vendor, product)])
        return 0
    if args.parse_version:
        vendor, _, product = args.parse_version[0].partition(":")
        try:
            out = json.loads(Path(args.parse_version[1]).read_text(encoding="utf-8")).get("version_output")
        except (OSError, json.JSONDecodeError, AttributeError) as exc:
            print(f"vuln_gate: invalid input, failing closed: {exc}", file=sys.stderr)
            return 2
        version = parse_version(vendor, product, out)
        if version is None:
            print(f"vuln_gate: no {vendor}:{product} version in {out!r}", file=sys.stderr)
            return 2
        print(version)
        return 0
    try:
        if not args.target and not args.image:
            raise GateInputError("at least one --target or --image is required")
        if not args.scanner_version or not args.scanner_db:
            raise GateInputError("--scanner-version and --scanner-db are required (scanner provenance)")
        scanner = load_scanner(args.scanner_version, json.loads(args.scanner_db.read_text(encoding="utf-8")))
        scanner["db_status_sha256"] = sha256_file(args.scanner_db)
        today = dt.date.fromisoformat(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
        targets = []
        reports: dict[str, dict] = {}
        for spec in args.target:
            parts = spec.split("=", 2)
            if len(parts) != 3:
                raise GateInputError(f"--target must be NAME=source=PATH, got {spec!r}")
            name, kind, path = parts
            if kind != "source":
                raise GateInputError(f"--target {name}: kind {kind!r}; images must be given with --image (SBOM binding)")
            rp = Path(path)
            sreport = json.loads(rp.read_text(encoding="utf-8"))
            receipt = check_scanner(sreport, f"report of {name}", scanner)
            targets.append((name, kind, sreport))
            reports[name] = {"report_sha256": sha256_file(rp), "scan": receipt}
        names = []
        gaps_by_image: dict[str, dict[str, tuple[tuple[str, str], ...]]] = {}
        sboms: dict[str, dict] = {}
        for spec in args.image:
            name, sep, rest = spec.partition("=")
            paths = rest.split("=")
            if not sep or len(paths) not in (2, 3) or not all(paths):
                raise GateInputError(f"--image must be NAME=SBOM=REPORT[=DIRECT], got {spec!r}")
            sp, rp = Path(paths[0]), Path(paths[1])
            sbom = json.loads(sp.read_text(encoding="utf-8"))
            report = json.loads(rp.read_text(encoding="utf-8"))
            direct = json.loads(Path(paths[2]).read_text(encoding="utf-8")) if len(paths) == 3 else None
            receipt = check_scanner(report, f"report of {name}", scanner)
            if direct is not None:
                check_scanner(direct, f"direct scan of {name}", scanner)
            binding = bind_image(name, sbom, report, direct)
            if name in gaps_by_image:
                raise GateInputError(f"image target given twice: {name}")
            gaps_by_image[name] = binary_gaps(name, sbom)
            sboms[name] = sbom
            targets.append((name, "image", report))
            names.append(name)
            reports[name] = {"report_sha256": sha256_file(rp), "sbom_sha256": sha256_file(sp),
                             "binding": binding, "direct_checked": direct is not None, "components": [],
                             "canaries": [],
                             "scan": receipt}
        for spec in args.component:
            parts = spec.split("=")
            if len(parts) != 4 or not all(parts):
                raise GateInputError(f"--component must be NAME=PATH=EVIDENCE=REPORT, got {spec!r}")
            name, path, ep, cp = parts
            if name not in gaps_by_image:
                raise GateInputError(f"--component {name}: no such --image")
            evidence = json.loads(Path(ep).read_text(encoding="utf-8"))
            creport = json.loads(Path(cp).read_text(encoding="utf-8"))
            creceipt = check_scanner(creport, f"--component {name}={path} report", scanner)
            record = bind_component(name, path, gaps_by_image[name], evidence, creport,
                                    image_identities(reports[name]["binding"]), sbom_file_sha256(sboms[name], path))
            if any((c["path"], c["vendor"], c["product"]) == (path, record["vendor"], record["product"])
                   for c in reports[name]["components"]):
                raise GateInputError(f"--component {name}={path} {record['vendor']}:{record['product']} given twice")
            n, k, base = next(t for t in targets if t[0] == name)
            merged = {**base, "matches": list(base.get("matches") or []) + list(creport.get("matches") or [])}
            targets[[t[0] for t in targets].index(name)] = (n, k, merged)
            record.update(evidence_sha256=sha256_file(Path(ep)), report_sha256=sha256_file(Path(cp)), scan=creceipt)
            reports[name]["components"].append(record)
        for spec in args.canary:
            parts = spec.split("=")
            if len(parts) != 3 or not all(parts) or parts[1].count(":") != 1:
                raise GateInputError(f"--canary must be NAME=VENDOR:PRODUCT=REPORT, got {spec!r}")
            name, cp, rp = parts
            vendor, product = cp.split(":")
            if name not in gaps_by_image:
                raise GateInputError(f"--canary {name}: no such --image")
            if not any((vendor, product) in cpes for cpes in gaps_by_image[name].values()):
                raise GateInputError(f"--canary {name}={cp}: the image has no uncataloged binary of that CPE")
            if any(c["cpe"].split(":")[3:5] == [vendor, product] for c in reports[name]["canaries"]):
                raise GateInputError(f"--canary {name}={cp} given twice")
            canary = json.loads(Path(rp).read_text(encoding="utf-8"))
            receipt = check_scanner(canary, f"--canary {name}={cp} report", scanner)
            record = check_canary(name, vendor, product, canary)
            record.update(report_sha256=sha256_file(Path(rp)), scan=receipt)
            reports[name]["canaries"].append(record)
        for name, gaps in gaps_by_image.items():
            need = {(path, v, p) for path, cpes in gaps.items() for v, p in cpes}
            missing = sorted(need - {(c["path"], c["vendor"], c["product"]) for c in reports[name]["components"]})
            if missing:
                raise GateInputError(f"SBOM of {name}: binary {missing[0][0]} is not cataloged by Syft and no "
                                     f"--component report of {missing[0][1]}:{missing[0][2]} covers it "
                                     f"({len(missing)} uncovered)")
            have = {tuple(c["cpe"].split(":")[3:5]) for c in reports[name]["canaries"]}
            dead = sorted({(v, p) for _, v, p in need} - have)
            if dead:
                raise GateInputError(f"SBOM of {name}: no --canary for {dead[0][0]}:{dead[0][1]}, so a clean component "
                                     "scan of it proves nothing")
        if args.require_targets:
            check_coverage(names, *required_targets(args.require_targets))
        summary = evaluate(targets, load_exceptions(args.exceptions), load_approvers(args.approvers), today, args.scope)
        summary["commit"] = args.commit or "UNVERIFIED"
        summary["scanner"] = scanner
        # the receipt: this exact invocation, the scanner/DB above and each report's sha256 + Grype receipt below,
        # all under one commit
        summary["invocation"] = ["python", "-m", "app.vuln_gate", *(sys.argv[1:] if argv is None else argv)]
        for t in summary["targets"]:
            t.update(reports[t["name"]])
        if args.base_policy:
            if not args.require_targets:
                raise GateInputError("--base-policy needs --require-targets (every target scanned in this run)")
            from . import base_policy  # noqa: PLC0415
            base_policy.apply(summary, args.base_policy.resolve(), sboms)
    except (GateInputError, OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"vuln_gate: invalid input, failing closed: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    if args.summary_json:
        args.summary_json.write_text(text, encoding="utf-8")
    md = render_markdown(summary)
    if args.summary_md:
        args.summary_md.write_text(md, encoding="utf-8")
    print(md)
    return 0 if summary["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
