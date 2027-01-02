#!/usr/bin/env python3
"""dockerfile_secret_copy_check.py: no image built from this repository can receive a .env or another secret file
through COPY or ADD (directive 11, B3; a condition of keeping GHCR private and of O7).

Two checks on every Dockerfile tracked in git, each against its build context (CONTEXTS; a Dockerfile that is not
declared there fails, so a new image cannot skip the check):

    D-NAME    a COPY/ADD source (from the build context, not --from=, not a URL) whose own name is a secret name
    D-PROBE   a directory or glob source: secret probe files (PROBES) are placed in it, the context's .dockerignore
              is applied, and any probe that would still be sent to the builder fails. This is the case of
              `COPY app ./app` with an untracked app/.env on the build host: `.env` in .dockerignore matches the
              context root only, `**/.env` matches everywhere.

.dockerignore semantics follow Docker's patternmatcher: paths relative to the context, `*` and `?` do not cross
`/`, `**` crosses any number of directories, a pattern that matches a directory excludes what is under it, later
`!` lines re-include. Exit 0 when nothing fails.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

# Dockerfile -> build context, as .github/workflows/ci.yml builds them (tests/test_dockerfile_secret_copy_check.py
# checks that every Dockerfile in git is declared here)
CONTEXTS = {
    "Dockerfile": ".",
    "toolsmith_runtime/Dockerfile": ".",
    "browser_worker/Dockerfile": "browser_worker",
    "sandbox_worker/Dockerfile": "sandbox_worker",
    "deploy/offsite/Dockerfile": "deploy/offsite",
    "deploy/pgvector/Dockerfile": "deploy/pgvector",
    "deploy/sftp-it/Dockerfile": "deploy/sftp-it",
    "deploy/vault/Dockerfile": "deploy/vault",
}

SECRET_NAME = re.compile(
    r"^(\.env(\..*)?|.*\.env|.*\.(pem|key|p12|pfx|jks|keystore)|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|secrets?"
    r"|\.git-credentials|\.npmrc|\.pypirc|\.netrc|\.htpasswd|credentials(\..*)?\.json|service[-_]account.*\.json)$",
    re.I)
# the .pub halves are public, but a key pair is copied together or not at all
PROBES = (".env", ".env.local", "prod.env", "server.pem", "tls.key", "id_rsa", "id_ed25519", "secrets/token",
          "sub/.env", "sub/deeper/.env.production", ".git-credentials", ".npmrc", ".pypirc", ".netrc",
          "credentials.json", "service-account-prod.json", "keystore.p12")


def logical_lines(text: str) -> list[str]:
    out, cur = [], ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if not cur and line.lstrip().startswith("#"):
            continue
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        out.append(cur + line)
        cur = ""
    if cur:
        out.append(cur)
    return out


def copy_sources(dockerfile_text: str) -> list[str]:
    """Build-context sources of every COPY/ADD (shell or JSON form); --from= stages and URLs are not the context."""
    sources: list[str] = []
    for line in logical_lines(dockerfile_text):
        m = re.match(r"^\s*(COPY|ADD)\s+(.*)$", line, re.I)
        if not m:
            continue
        rest = m.group(2).strip()
        if rest.startswith("["):
            import json
            args = json.loads(rest)
        else:
            args = rest.split()
        flags = [a for a in args if a.startswith("--")]
        paths = [a for a in args if not a.startswith("--")]
        if any(f.startswith("--from") for f in flags) or len(paths) < 2:
            continue
        for src in paths[:-1]:
            if re.match(r"^[a-z]+://", src) or src.startswith("git@"):
                continue
            sources.append(src)
    return sources


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + "$")


def read_dockerignore(context: Path) -> list[tuple[bool, re.Pattern[str]]]:
    f = context / ".dockerignore"
    rules: list[tuple[bool, re.Pattern[str]]] = []
    if not f.exists():
        return rules
    for raw in f.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        pat = str(PurePosixPath(line[1:].strip() if neg else line)).lstrip("/")
        rules.append((neg, _pattern_regex(pat)))
    return rules


def ignored(rel: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    parts = rel.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    state = False
    for neg, rx in rules:
        if any(rx.match(p) for p in prefixes):
            state = not neg
    return state


def check(root: Path = ROOT, contexts: dict[str, str] = CONTEXTS) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []
    tracked = subprocess.run(["git", "-C", str(root), "ls-files"], capture_output=True, text=True,
                             check=True).stdout.split("\n")
    dockerfiles = sorted(f for f in tracked if re.search(r"(^|/)(Dockerfile|Containerfile)[^/]*$", f))
    for df in dockerfiles:
        if df not in contexts:
            results.append(("D-CONTEXT", False, f"{df}: no build context declared in CONTEXTS"))
            continue
        ctx = root / contexts[df]
        rules = read_dockerignore(ctx)
        for src in copy_sources((root / df).read_text(encoding="utf-8")):
            rel = str(PurePosixPath(src)).lstrip("/")
            name = PurePosixPath(rel).name
            if SECRET_NAME.match(name):
                results.append(("D-NAME", False, f"{df}: COPY/ADD {src} is a secret name"))
                continue
            is_glob = any(c in rel for c in "*?[")
            is_dir = rel in (".", "") or (ctx / rel).is_dir()
            if not (is_glob or is_dir):
                continue
            base = str(PurePosixPath(rel).parent) if is_glob else rel
            leaks = []
            for probe in PROBES:
                first = probe.split("/", 1)[0]
                if is_glob and not fnmatch.fnmatchcase(first, PurePosixPath(rel).name):
                    continue
                path = probe if base in (".", "") else f"{base}/{probe}"
                if not ignored(path, rules):
                    leaks.append(path)
            results.append(("D-PROBE", not leaks, f"{df}: COPY/ADD {src} (context {contexts[df]}): "
                            + (f"{len(leaks)} secret probes would be sent, e.g. {', '.join(leaks[:3])}"
                               if leaks else "every secret probe excluded by .dockerignore")))
    return results


def main() -> int:
    results = check()
    for label, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'} {label}: {detail}")
    failed = sum(not ok for _, ok, _ in results)
    print(f"dockerfile secret copy check: {len(results)} checks, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
