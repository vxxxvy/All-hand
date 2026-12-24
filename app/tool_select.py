"""Tool orchestration: which discovered tools fit a task, chosen from the task's own words.

A role's builtins are fixed by its definition (app/agents.py ROLES). Tools found by discovery (app/tool_loader.py),
MCP servers and promoted generated tools carry their own roles; on top of that, suggest() adds to an agent the
external tools whose name and description match its task, so a newly imported tool is used by the agent that needs it
without editing any role. Only tools that would run without a request are suggested (effective tier auto, side effect
read/compute, not forbidden); everything still goes through tool_registry.call.

Scoring is deterministic and cheap (no model call): the task and each tool are reduced to word stems (Arabic and
Latin; Arabic articles and common prefixes are stripped, plurals are cut to a short stem), and a tool scores the
weighted overlap (name words x3, description words x1), divided by a soft length norm. A tool needs a minimum score.
"""
from __future__ import annotations

import math
import re

from . import tool_registry as reg

WORD = re.compile(r"[a-z0-9]+|[\u0600-\u06ff]+")
STOP = {"the", "and", "for", "with", "from", "that", "this", "into", "your", "you", "are", "use", "tool", "tools",
        "of", "to", "in", "on", "a", "an", "or", "is", "by", "it", "as", "be", "args", "input", "output", "json",
        "في", "من", "على", "إلى", "الى", "عن", "مع", "هذا", "هذه", "التي", "الذي", "أو", "او", "ثم", "كل", "لي", "لو",
        "أداة", "اداة", "الأداة", "باستخدام", "استخدم"}
MIN_SCORE = 2.0
_AR_PREFIX = ("وال", "بال", "كال", "فال", "لل", "ال")


def stem(w: str) -> str:
    w = w.lower()
    if re.match(r"[\u0600-\u06ff]", w):
        for p in _AR_PREFIX:
            if w.startswith(p) and len(w) - len(p) >= 3:
                w = w[len(p):]
                break
        for suf in ("ات", "ون", "ين", "ها", "ة"):
            if w.endswith(suf) and len(w) - len(suf) >= 3:
                w = w[: -len(suf)]
                break
        return w
    for suf in ("ing", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def words(text: str) -> set[str]:
    out = set()
    for w in WORD.findall((text or "").lower().replace("_", " ").replace(".", " ").replace(":", " ")):
        if len(w) >= 3 and w not in STOP:
            out.add(stem(w))
    return out


def score(task_words: set[str], spec: reg.ToolSpec) -> float:
    name_w = words(spec.name.split(":", 1)[-1])
    desc_w = words(spec.description[:600])
    s = 3.0 * len(task_words & name_w) + 1.0 * len(task_words & (desc_w - name_w))
    return s / (1.0 + math.log1p(len(desc_w) / 20.0))


def candidates() -> list[reg.ToolSpec]:
    ovs = reg.overrides()
    out = []
    for name, spec in reg.all_tools().items():
        if not spec.is_external or name in reg.OWNER_ACTION_TOOLS:
            continue
        eff = reg.effective(spec, ovs.get(name) or {})
        if eff.tier == "auto" and eff.side_effect in ("read", "compute"):
            out.append(spec)
    return out


def suggest(task: str, k: int = 4) -> list[dict]:
    """[{"tool", "score"}] best first; [] when no external tool fits the task."""
    tw = words(task)
    if not tw:
        return []
    ranked = sorted(((score(tw, s), s.name) for s in candidates()), key=lambda x: (-x[0], x[1]))
    return [{"tool": n, "score": round(v, 2)} for v, n in ranked[:k] if v >= MIN_SCORE]
