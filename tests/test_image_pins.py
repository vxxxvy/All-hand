"""Every external container image AGOS builds from or runs is pinned by digest.

A tag (`python:<version>-slim`, `latest`) is a pointer the registry can move: the same recipe can then build or run
different bytes on different days, and no SBOM, scan or receipt describes what actually ran. The environment directive
(docs/environment/ENVIRONMENT_DESIGN.md §2.4) requires `@sha256:` everywhere. This test reads the recipes themselves,
deterministically and offline, so a regression fails CI instead of being caught by review.
"""
import re
from pathlib import Path

from app import toolsmith

ROOT = Path(__file__).resolve().parent.parent
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
# images this repository builds itself and runs locally in CI (docker build -t <name>): not pulled from a registry
LOCAL = {"all-hand", "agos-browser", "agos-sandbox"}


def _dockerfiles():
    return sorted(p for p in ROOT.rglob("Dockerfile*") if "node_modules" not in p.parts and ".git" not in p.parts)


def _from_images(path: Path):
    stages, images = set(), []
    for line in path.read_text().splitlines():
        m = re.match(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
        if m:
            if m.group(1) not in stages:  # FROM <earlier stage> is not a registry image
                images.append(m.group(1))
            if m.group(2):
                stages.add(m.group(2))
    return images


def test_there_are_dockerfiles_to_check():
    names = {str(p.relative_to(ROOT)) for p in _dockerfiles()}
    assert {"Dockerfile", "sandbox_worker/Dockerfile", "browser_worker/Dockerfile", "deploy/offsite/Dockerfile"} <= names


def test_every_dockerfile_base_image_is_pinned_by_digest():
    loose = [f"{p.relative_to(ROOT)}: {img}" for p in _dockerfiles() for img in _from_images(p) if not DIGEST.search(img)]
    assert loose == [], "base images without @sha256 digest:\n" + "\n".join(loose)


def _loose_in_workflow_line(line: str):
    """Registry images on one workflow line that are not pinned (docker pull <img>, or an image token in a docker run /
    continuation line: a reference with a registry path or a tag)."""
    out = []
    m = re.search(r"\bdocker\s+pull\s+(?:-q\s+)?(\S+)", line)
    if m and not DIGEST.search(m.group(1)):
        out.append(m.group(1))
    for tok in re.findall(r"(?<![\w/=.-])([a-z0-9][a-z0-9.-]*(?:/[a-z0-9._-]+)+(?::[\w.-]+)?(?:@sha256:[0-9a-f]{64})?)(?=\s|$)",
                          line):
        if tok in LOCAL or tok.startswith(("http", "./")) or "/" not in tok:
            continue
        if re.match(r"^(?:[\w.-]+\.\w+/|hashicorp/|library/|mcr\.|ghcr\.|docker\.io/|quay\.io/)", tok) \
                and not DIGEST.search(tok) and tok not in out:
            out.append(tok)
    return out


def test_the_workflow_check_is_not_vacuous():
    assert _loose_in_workflow_line("      - run: docker pull -q python:3.13") == ["python:3.13"]
    assert _loose_in_workflow_line("            hashicorp/vault:1.21 server -dev") == ["hashicorp/vault:1.21"]
    assert _loose_in_workflow_line("  docker run --rm ghcr.io/org/tool:v1 x") == ["ghcr.io/org/tool:v1"]
    assert _loose_in_workflow_line("            hashicorp/vault@sha256:" + "a" * 64 + " server -dev") == []
    assert _loose_in_workflow_line("        run: docker run --rm all-hand python -c x") == []


def test_every_image_ci_pulls_or_runs_is_pinned_by_digest():
    loose = [f"{wf.name}:{n}: {img}"
             for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
             for n, line in enumerate(wf.read_text().splitlines(), 1)
             for img in _loose_in_workflow_line(line)]
    assert loose == [], "images in CI without @sha256 digest:\n" + "\n".join(loose)


def test_the_toolsmith_isolation_image_is_built_from_a_pinned_recipe_and_never_pulled():
    """Owner decision 2026-12-18: DEFAULT_IMAGE is agos-toolsmith, a local image built from toolsmith_runtime/Dockerfile
    (base pinned by digest, packages by snapshot). `--pull never`: a missing image fails, a registry is never asked."""
    assert toolsmith.DEFAULT_IMAGE == "agos-toolsmith"
    flags = list(toolsmith.DOCKER_FLAGS)
    assert flags[flags.index("--pull") + 1] == "never"
    assert toolsmith.docker_cmd()[:2] == ["docker", "run"] and "never" in toolsmith.docker_cmd()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "docker build -q -t agos-toolsmith -f toolsmith_runtime/Dockerfile ." in ci, "CI must build what runs"
    assert all(DIGEST.search(i) for i in _from_images(ROOT / "toolsmith_runtime" / "Dockerfile"))


def test_the_python_base_is_the_same_digest_everywhere():
    """One Python base, one digest: the app, the sandbox and the toolsmith image must not drift apart."""
    bases = {img for p in (ROOT / "Dockerfile", ROOT / "sandbox_worker" / "Dockerfile",
                           ROOT / "toolsmith_runtime" / "Dockerfile") for img in _from_images(p)}
    assert len(bases) == 1 and next(iter(bases)).startswith("python:3.12") and DIGEST.search(next(iter(bases))), bases


def test_image_defaults_in_shell_scripts_are_pinned_by_digest():
    """deploy/ and tests/integration/ scripts name their images in *_IMAGE variables (overridable by env).
    The default must be pinned; an override is the operator's explicit choice."""
    loose = []
    for sh in sorted([*(ROOT / "deploy").rglob("*.sh"), *(ROOT / "tests" / "integration").rglob("*.sh")]):
        text = sh.read_text()
        for n, line in enumerate(text.splitlines(), 1):
            for m in re.finditer(r"\b\w*IMAGE(?:=\"?\$\{\w+:-|=\"?)([^\s\"}]+)", line):
                value = m.group(1)
                if DIGEST.search(value) or value.startswith("$"):  # "$X" is the operator's override, not a default
                    continue
                if BUILT_DEFAULTS.get((str(sh.relative_to(ROOT)), value)) and _builds_here(text, BUILT_DEFAULTS[
                        (str(sh.relative_to(ROOT)), value)]):
                    continue
                loose.append(f"{sh.relative_to(ROOT)}:{n}: {value}")
    assert loose == [], "image defaults without @sha256 digest:\n" + "\n".join(loose)


# A default may instead be an agos-* image the SAME script builds from a repo Dockerfile (whose bases are pinned by
# test_every_dockerfile_base_image_is_pinned_by_digest). Owner decision 2026-12-18: the restore drill runs agos-pgvector.
BUILT_DEFAULTS = {("deploy/restore-check.sh", "agos-pgvector:restore-check"): "pgvector/Dockerfile"}


def _builds_here(text: str, dockerfile: str) -> bool:
    return any(re.search(r"\bdocker\s+build\b", ln) and f"/{dockerfile}" in ln and not ln.lstrip().startswith("#")
               for ln in text.splitlines()) and (ROOT / "deploy" / dockerfile).is_file()


def test_the_restore_drill_defaults_to_the_built_agos_pgvector():
    text = (ROOT / "deploy" / "restore-check.sh").read_text()
    assert "IMAGE=agos-pgvector:restore-check" in text
    assert _builds_here(text, "pgvector/Dockerfile")
    assert "pgvector/pgvector" not in "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    df = (ROOT / "deploy" / "pgvector" / "Dockerfile").read_text()
    # the restore manifest compares extversion: the drill must carry the documented db image's pgvector (1.0.0)
    assert "ARG PGVECTOR_TAG=v1.0.0" in df and 'grep -Fx "1.0.0"' in df


def test_a_built_default_needs_the_build_line(tmp_path):
    assert not _builds_here("IMAGE=agos-pgvector:restore-check\n# docker build -f x/pgvector/Dockerfile\n",
                            "pgvector/Dockerfile")
    assert not _builds_here("docker build -f x/nope/Dockerfile\n", "nope/Dockerfile")
