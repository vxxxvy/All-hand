"""Deterministic contract for an OSS project manifest (policy §5) and the L0-L7 evidence gate (§6).

Why: the policy says an integration level may never be claimed without evidence, and that missing evidence is
recorded as UNVERIFIED instead of a guess. Prose alone cannot enforce that — a manifest written by hand or by a
future import tool can leave `integration.level: L5` next to empty `tool_contracts`, and nothing notices. This
module turns §5 into a checked structure and §6 into a cumulative evidence gate, so the claim and the evidence
are compared by code, not by the reviewer's patience.

What it does NOT do: it never checks that the evidence is *true*. A path in `verification.restore_test` is
checked for being a non-UNVERIFIED value, not for existing or for having been run. Passing this validator means
"no level is claimed beyond the fields that are filled"; the truth of each field is still the reviewer's job, and
the policy's rule that every level needs independent proof stands.

Deterministic and offline: no network, no clock, no filesystem writes. Bad input is a list of problems, never an
exception out of `validate`.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

LEVELS = ("L0", "L1", "L2", "L3", "L4", "L5", "L6", "L7")
UNVERIFIED = "UNVERIFIED"

_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_URL = re.compile(r"^https://[^\s]+$")
_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
_SPDX = re.compile(r"^[A-Za-z0-9.+-]+(?: (?:AND|OR|WITH) [A-Za-z0-9.+-]+)*$")

_ENUM_SOURCE = {
    "git_history": ("complete", "partial", "unavailable"),
    "branches_tags": ("complete", "selected", "unavailable"),
    "lfs": ("not_used", "fetched_and_verified", "incomplete"),
    "submodules": ("not_used", "fetched_and_verified", "incomplete"),
}
_ENUM_RUNTIME = ("container", "service", "library", "other")

# §5, as data: every key is required, and an unknown key is an error (a typo must not silently pass).
SPEC: dict = {
    "project_id": ("id",),
    "name": ("text", 1, 200),
    "upstream_url": ("url",),
    "mirror_url": ("url_or_null",),
    "imported_commit": ("sha_or_null",),
    "last_verified_at": ("ts_or_null",),
    "license": ("obj", {
        "expression": ("spdx_or_unverified",),
        "evidence": ("value_or_unverified",),
    }),
    "source": ("obj", {
        "git_history": ("enum", _ENUM_SOURCE["git_history"]),
        "branches_tags": ("enum", _ENUM_SOURCE["branches_tags"]),
        "lfs": ("enum", _ENUM_SOURCE["lfs"]),
        "submodules": ("enum", _ENUM_SOURCE["submodules"]),
    }),
    "runtime": ("obj", {
        "type": ("enum", _ENUM_RUNTIME),
        "image_digest": ("value_or_null",),
        "build_recipe": ("value_or_null",),
    }),
    "capabilities": ("obj", {
        "original_inventory": ("value_or_null",),
        "agos_exposed": ("list",),
        "known_gaps": ("list",),
    }),
    "integration": ("obj", {
        "level": ("enum", LEVELS),
        "adapter_path": ("value_or_null",),
        "tool_contracts": ("list",),
        "orchestrator_receipt_tests": ("list",),
    }),
    "security": ("obj", {
        "permissions": ("list",),
        "network_egress": ("list",),
        "secrets_required": ("list",),
        "threat_review": ("value_or_unverified",),
    }),
    "verification": ("obj", {
        "tests": ("list",),
        "sbom": ("value_or_null",),
        "provenance_receipt": ("value_or_null",),
        "restore_test": ("value_or_unverified",),
    }),
}


class ManifestError(ValueError):
    """A manifest that cannot even be read as a document (unknown indentation, duplicate key, no value)."""


# ------------------------------------------------------------------ loading (JSON, or the YAML subset below)
def load(path) -> dict:
    """Parse one manifest. `.json` uses the stdlib; `.yaml`/`.yml` uses the documented subset in this module."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix == ".json":
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ManifestError(f"{p}: JSON غير صالح: {str(e)[:120]}") from None
    else:
        doc = _parse_yaml(text)
    if not isinstance(doc, dict):
        raise ManifestError(f"{p}: الجذر يجب أن يكون كائنًا.")
    return doc


def _parse_yaml(text: str) -> dict:
    """A strict subset of YAML: nested mappings by indentation, lists of scalars, `[]`, `{}`, quotes, null, bool.

    Deliberately not a YAML implementation: anything outside the subset is refused rather than guessed (no
    anchors, tags, multi-line scalars, flow collections beyond the two empty ones). Comments must be on their own
    line, so a `#` inside a value stays literal.
    """
    lines = []
    for n, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw:
            raise ManifestError(f"السطر {n}: استخدم مسافات لا محارف جدولة.")
        body = raw.strip()
        if not body or body.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, body, n))
    if not lines:
        raise ManifestError("الملف فارغ.")
    doc, i = _parse_block(lines, 0, lines[0][0], "<yaml>")
    if i != len(lines):
        raise ManifestError(f"السطر {lines[i][2]}: محاذاة غير متوقعة.")
    if not isinstance(doc, dict):
        raise ManifestError("الجذر يجب أن يكون كائنًا.")
    return doc


def _parse_block(lines, i, indent, where):
    if i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
        items = []
        while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
            items.append(_scalar(lines[i][1][2:], lines[i][2], where))
            i += 1
        return items, i
    out: dict = {}
    while i < len(lines):
        ind, body, n = lines[i]
        if ind < indent:
            break
        if ind > indent:
            raise ManifestError(f"السطر {n}: إزاحة غير متوقعة.")
        if body.startswith("- "):
            raise ManifestError(f"السطر {n}: عنصر قائمة حيث كان المتوقع مفتاحًا.")
        key, sep, rest = body.partition(":")
        key, rest = key.strip(), rest.strip()
        if not sep or not key:
            raise ManifestError(f"السطر {n}: مفتاح بلا ':'.")
        if key in out:
            raise ManifestError(f"السطر {n}: مفتاح مكرر '{key}'.")
        i += 1
        if rest:
            out[key] = _scalar(rest, n, where)
        elif i < len(lines) and lines[i][0] > ind:
            out[key], i = _parse_block(lines, i, lines[i][0], where)
        elif i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
            out[key], i = _parse_block(lines, i, ind, where)
        else:
            raise ManifestError(f"السطر {n}: المفتاح '{key}' بلا قيمة (اكتب null صراحة).")
    return out, i


def _scalar(token: str, line: int, where):
    t = token.strip()
    if t in ("null", "~", "Null", "NULL"):
        return None
    if t in ("true", "True", "TRUE"):
        return True
    if t in ("false", "False", "FALSE"):
        return False
    if t == "[]":
        return []
    if t == "{}":
        return {}
    if len(t) >= 2 and t[0] == '"' and t[-1] == '"':
        try:
            return json.loads(t)
        except ValueError:
            raise ManifestError(f"السطر {line}: نص بين علامتي اقتباس غير صالح.") from None
    if len(t) >= 2 and t[0] == "'" and t[-1] == "'":
        return t[1:-1].replace("''", "'")
    if re.fullmatch(r"-?[0-9]+", t):
        return int(t)
    if re.fullmatch(r"-?[0-9]+[.][0-9]+", t):
        return float(t)
    if t and t[0] in "\"'":
        raise ManifestError(f"السطر {line}: علامة اقتباس غير مغلقة.")
    return t


# ------------------------------------------------------------------ §5: structure
def validate(doc, source: str = "<manifest>") -> list[str]:
    """Every structural problem in `doc`, in a stable order. Never raises for bad input."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return [f"{source}: الجذر يجب أن يكون كائنًا."]
    for key, spec in SPEC.items():
        if key not in doc:
            problems.append(f"{source}: حقل مطلوب مفقود '{key}'.")
            continue
        _check(doc[key], spec, key, problems, source)
    for key in doc:
        if key not in SPEC:
            problems.append(f"{source}: حقل غير معروف '{key}' (لا تُضف حقولًا خارج عقد §5).")
    return problems


def _check(value, spec, path, problems, source):
    kind = spec[0]
    if kind == "id":
        if not isinstance(value, str) or not _ID.match(value):
            problems.append(f"{source}: {path} يجب أن يطابق [a-z0-9][a-z0-9._-]{{1,63}}.")
    elif kind == "text":
        lo, hi = spec[1], spec[2]
        if not isinstance(value, str) or not (lo <= len(value) <= hi):
            problems.append(f"{source}: {path} نص مطلوب بطول {lo}-{hi}.")
    elif kind == "url":
        if not isinstance(value, str) or not _URL.match(value):
            problems.append(f"{source}: {path} يجب أن يكون رابط https.")
    elif kind == "url_or_null":
        if value is not None and (not isinstance(value, str) or not _URL.match(value)):
            problems.append(f"{source}: {path} رابط https أو null.")
    elif kind == "sha_or_null":
        if value is not None and (not isinstance(value, str) or not _SHA.match(value)):
            problems.append(f"{source}: {path} يجب أن يكون SHA-1 كاملًا (40 خانة سداسية عشرية) أو null.")
    elif kind == "ts_or_null":
        if value is not None and (not isinstance(value, str) or not _TS.match(value)):
            problems.append(f"{source}: {path} يجب أن يكون وقت UTC بصيغة YYYY-MM-DDTHH:MM:SSZ أو null.")
    elif kind == "spdx_or_unverified":
        if value == UNVERIFIED:
            return
        if not isinstance(value, str) or not _SPDX.match(value):
            problems.append(f"{source}: {path} تعبير SPDX أو UNVERIFIED.")
    elif kind == "value_or_unverified":
        if value != UNVERIFIED and (value is None or isinstance(value, (dict, list))):
            problems.append(f"{source}: {path} مسار أو رابط أو UNVERIFIED.")
    elif kind == "value_or_null":
        if value is not None and (not isinstance(value, str) or not value.strip()):
            problems.append(f"{source}: {path} نص غير فارغ أو null.")
    elif kind == "list":
        if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
            problems.append(f"{source}: {path} قائمة نصوص ([]) عند عدم وجودها.")
    elif kind == "enum":
        allowed = spec[1]
        if value not in allowed:
            problems.append(f"{source}: {path} إحدى القيم: {', '.join(allowed)}.")
    elif kind == "obj":
        if not isinstance(value, dict):
            problems.append(f"{source}: {path} كائن.")
            return
        for key, sub in spec[1].items():
            if key not in value:
                problems.append(f"{source}: {path}.{key} مطلوب.")
            else:
                _check(value[key], sub, f"{path}.{key}", problems, source)
        for key in value:
            if key not in spec[1]:
                problems.append(f"{source}: {path}.{key} غير معروف.")
    else:  # pragma: no cover - a typo in SPEC itself
        raise AssertionError(kind)


# ------------------------------------------------------------------ §6: the evidence gate
def missing_for(doc: dict, level: str) -> list[str]:
    """What §6 requires for `level` that this manifest does not evidence (cumulative; [] means it is evidenced)."""
    if level not in LEVELS:
        raise ValueError(level)
    need: list[str] = []
    idx = LEVELS.index(level)
    lic = doc.get("license") or {}
    src = doc.get("source") or {}
    run = doc.get("runtime") or {}
    cap = doc.get("capabilities") or {}
    inte = doc.get("integration") or {}
    ver = doc.get("verification") or {}

    if idx >= 1:
        if lic.get("expression") in (None, UNVERIFIED):
            need.append("license.expression")
        if lic.get("evidence") in (None, UNVERIFIED):
            need.append("license.evidence")
    if idx >= 2:
        if not doc.get("imported_commit"):
            need.append("imported_commit")
        if not doc.get("mirror_url"):
            need.append("mirror_url")
        if src.get("git_history") in (None, "unavailable"):
            need.append("source.git_history")
        if src.get("lfs") in (None, "incomplete"):
            need.append("source.lfs")
        if src.get("submodules") in (None, "incomplete"):
            need.append("source.submodules")
        if ver.get("restore_test") in (None, UNVERIFIED):
            need.append("verification.restore_test")
    if idx >= 3:
        if run.get("type") in (None, ""):
            need.append("runtime.type")
        if not run.get("build_recipe"):
            need.append("runtime.build_recipe")
        if run.get("type") == "container" and not run.get("image_digest"):
            need.append("runtime.image_digest")
    if idx >= 4:
        if not ver.get("tests"):
            need.append("verification.tests")
    if idx >= 5:
        if not cap.get("original_inventory"):
            need.append("capabilities.original_inventory")
        if not inte.get("adapter_path"):
            need.append("integration.adapter_path")
        if not inte.get("tool_contracts"):
            need.append("integration.tool_contracts")
    if idx >= 6:
        if not inte.get("orchestrator_receipt_tests"):
            need.append("integration.orchestrator_receipt_tests")
    if idx >= 7:
        if not ver.get("provenance_receipt"):
            need.append("verification.provenance_receipt")
        if not ver.get("sbom"):
            need.append("verification.sbom")
    return need


def evidenced_level(doc: dict) -> str:
    """The highest level whose §6 evidence is all present. Never above L7; L0 needs only a valid manifest."""
    best = "L0"
    for level in LEVELS[1:]:
        if missing_for(doc, level):
            break
        best = level
    return best


def declared_level(doc: dict) -> str | None:
    return ((doc.get("integration") or {}).get("level"))


def check(doc: dict, source: str = "<manifest>") -> dict:
    """Structure problems + a claim that outruns its evidence. This is the one call a report or CI should use."""
    problems = validate(doc, source)
    level = declared_level(doc)
    evidenced = evidenced_level(doc) if not problems else "L0"
    if not problems and level in LEVELS and LEVELS.index(level) > LEVELS.index(evidenced):
        gap = ", ".join(missing_for(doc, level))
        problems.append(
            f"{source}: المستوى المعلن {level} لا يسنده دليل؛ أعلى مستوى مُسند {evidenced}. الناقص: {gap}.")
    return {"source": source, "declared": level, "evidenced": evidenced, "problems": problems}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] != "check" or len(argv) < 2:
        print("الاستخدام: python -m app.oss_manifest check <manifest>...", file=sys.stderr)
        return 2
    bad = 0
    for path in argv[1:]:
        try:
            doc = load(path)
        except (OSError, ManifestError) as e:
            print(f"{path}: تعذّر القراءة — {e}")
            bad += 1
            continue
        result = check(doc, path)
        state = "سليم" if not result["problems"] else "مرفوض"
        print(f"{path}: {state} — المعلن {result['declared']}، المُسند {result['evidenced']}")
        for p in result["problems"]:
            print("  - " + p)
        bad += 1 if result["problems"] else 0
    return 1 if bad else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
