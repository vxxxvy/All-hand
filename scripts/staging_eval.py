#!/usr/bin/env python3
"""Staging evaluation of AGOS with a real model: each of the nine roles alone, then one multi-agent run.

Evidence kinds are never mixed; every report names its kind in `evidence`:
  scripted-model : --model scripted, a deterministic scripted model (tests the harness, proves NOTHING about quality)
  real-model     : --model real, the model configured in AGOS_EVAL_BASE_URL / AGOS_EVAL_MODEL / AGOS_EVAL_API_KEY,
                   reviewed by a verifier of ANOTHER vendor configured in AGOS_EVAL_VERIFIER_BASE_URL (https) /
                   AGOS_EVAL_VERIFIER_MODEL / AGOS_EVAL_VERIFIER_API_KEY (optional AGOS_EVAL_VERIFIER_VENDOR). The run is
                   refused before any case when the verifier is missing or is not independent of the agents' model
                   (app.orchestrator.reviewer_independent): a review by the same model is a second reading, not a check.

Isolation (docs/STAGING_EVAL.md): runs in this process only, against a fresh temporary state directory; every
database/production variable (SUPABASE_*, DATABASE_URL, TELEGRAM_*, GOOGLE_*, WHATSAPP_*, OPENROUTER_API_KEY, ...)
is removed BEFORE the app is imported, so memory, runs, vault and the approval center are in-process and empty. No
Telegram, mail or WhatsApp credential exists in that vault, so no message can leave. Refuses to start when
AGOS_ENV=production, on a host with production markers (/opt/agos-project, /data/vault), or when the output directory
is inside /data. The real model additionally needs a positive staging identity (guard): AGOS_ENV=staging,
AGOS_EVAL_STAGING=1, the root-owned marker /etc/agos-staging (fixed path) for this host name, and no production credential
in the environment (refused, not silently stripped). AGOS_VERIFIER_* set directly is refused for a real-model run: the
verifier comes from AGOS_EVAL_VERIFIER_* only, so the report names exactly the reviewer that was used.

Verdict (exit code): PASS (0) only when at least one case ran and every case finished `done` with all its tasks
`done`, no error, no failure event, an intact receipt chain and every check passing (the verifier check needs a
passing verdict, not just a score). Any failure is FAIL (1); otherwise a check that could not run makes the whole
evaluation INCOMPLETE (2). A refusal before running exits 3.

Per case it records: the model's public configuration (never the key), the input (goal and, for role cases, the
pinned one-task plan), the output, every task's verifier verdict, the run's receipt ledger (hash chain checked),
the tool calls, failures, timings, and the deterministic checks. A check that cannot run is `not_run`, never pass.

  python scripts/staging_eval.py --model scripted --out /tmp/agos-eval            # harness self-test
  AGOS_EVAL_STAGING=1 AGOS_EVAL_MODEL=... AGOS_EVAL_API_KEY=... \\
      AGOS_EVAL_VERIFIER_BASE_URL=https://... AGOS_EVAL_VERIFIER_MODEL=... AGOS_EVAL_VERIFIER_API_KEY=... \\
      python scripts/staging_eval.py --model real --out /tmp/agos-eval              # staging, real model
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STRIP = ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_KEY", "DATABASE_URL", "POSTGRES_DSN", "AGOS_PG_DSN",
         "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN",
         "WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "OPENROUTER_API_KEY", "TAVILY_API_KEY", "APP_ACCESS_CODE",
         "AGOS_API_KEY", "AGOS_ADMIN_CODE", "AGOS_VAULT_PATH", "AGOS_TOOLS_DIR", "AGOS_EFFECTS_PATH",
         "AGOS_REQUESTS_PATH", "MEMORY_TABLE", "AGOS_VERIFIER_BASE_URL", "AGOS_VERIFIER_MODEL", "AGOS_VERIFIER_KEY",
         "AGOS_VERIFIER_VENDOR")
SECRET_ENV = ("AGOS_EVAL_API_KEY", "AGOS_EVAL_VERIFIER_API_KEY")
# the reviewer of a real-model run (directive 10, D1): its own variables, mapped onto AGOS_VERIFIER_* by isolate()
VERIFIER_ENV = {"AGOS_EVAL_VERIFIER_BASE_URL": "AGOS_VERIFIER_BASE_URL", "AGOS_EVAL_VERIFIER_MODEL": "AGOS_VERIFIER_MODEL",
                "AGOS_EVAL_VERIFIER_API_KEY": "AGOS_VERIFIER_KEY", "AGOS_EVAL_VERIFIER_VENDOR": "AGOS_VERIFIER_VENDOR"}
DIRECT_VERIFIER = ("AGOS_VERIFIER_BASE_URL", "AGOS_VERIFIER_MODEL", "AGOS_VERIFIER_KEY", "AGOS_VERIFIER_VENDOR")


class Refused(SystemExit):
    def __init__(self, msg: str):
        print(msg, file=sys.stderr)
        super().__init__(3)
        self.msg = msg

    def __str__(self):
        return self.msg


PROD_ENVS = ("prod", "production")
PROD_MARKERS = ("/opt/agos-project", "/data/vault")  # the production checkout and the production vault volume
# present in the environment of a real-model run = this is (or was configured like) the production app: refuse
PROD_CREDENTIALS = ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_KEY", "DATABASE_URL", "POSTGRES_DSN",
                    "AGOS_PG_DSN", "TELEGRAM_BOT_TOKEN", "GOOGLE_REFRESH_TOKEN", "GOOGLE_CLIENT_SECRET", "WHATSAPP_TOKEN",
                    "OPENROUTER_API_KEY", "APP_ACCESS_CODE", "AGOS_ADMIN_CODE", "AGOS_API_KEY")
# The staging marker: one fixed path (no variable can move it), a regular file (not a symlink) owned by root and
# writable by root only, in a directory only root can write; so the user running the evaluation cannot create or
# replace it. AGOS_STAGING_MARKER, if set at all, is refused for a real-model run (it once moved the path).
MARKER_PATH = "/etc/agos-staging"
MARKER_ENV = "AGOS_STAGING_MARKER"


def marker_problem(path: str = MARKER_PATH, lstat=os.lstat) -> str:
    """'' when the marker at `path` and its directory are root-owned and not writable by anyone else, else why."""
    import stat as st  # noqa: PLC0415
    try:
        m = lstat(path)
    except OSError:
        return f"no staging marker at {path} (the owner writes `agos-staging <host name>` there, as root)"
    if not st.S_ISREG(m.st_mode):
        return f"the staging marker at {path} is not a regular file (symlinks are refused)"
    if m.st_uid != 0:
        return f"the staging marker at {path} is not owned by root"
    if m.st_mode & 0o022:
        return f"the staging marker at {path} is writable by group or others"
    try:
        d = lstat(os.path.dirname(path) or "/")
    except OSError:
        return "the staging marker's directory cannot be checked"
    if not st.S_ISDIR(d.st_mode):
        return f"the parent of the staging marker ({os.path.dirname(path)}) is not a directory"
    if d.st_uid != 0 or d.st_mode & 0o022:
        return f"the directory of the staging marker ({os.path.dirname(path)}) is not root-only writable"
    return ""


def guard(model: str, out: Path, env=os.environ, exists=os.path.exists, read=None, hostname=None,
          lstat=os.lstat) -> None:
    """Refuse anything that could touch production. Raised before the app is imported.

    The real model needs a positive staging identity, not only the absence of AGOS_ENV=production: AGOS_ENV must be
    `staging`, the host must carry the root-owned marker file /etc/agos-staging (fixed path, written once by the
    owner as root on the staging host) whose content is `agos-staging <this host name>`, no production marker path
    may exist, and no
    production credential may be in the environment. No software check can prove a host is not production; these
    make a run on the production host or with its configuration refuse instead of relying on one variable."""
    read = read or (lambda p: Path(p).read_text(encoding="utf-8"))
    hostname = hostname or socket.gethostname
    name = (env.get("AGOS_ENV") or "").strip().lower()
    if name in PROD_ENVS:
        raise Refused("refused: AGOS_ENV is production; this harness runs on staging only")
    hit = [p for p in PROD_MARKERS if exists(p)]
    if hit:
        raise Refused(f"refused: production markers on this host ({', '.join(hit)}); run on a separate staging host")
    if model == "real":
        if name != "staging":
            raise Refused("refused: --model real needs AGOS_ENV=staging (an explicit staging identity)")
        if env.get("AGOS_EVAL_STAGING") != "1":
            raise Refused("refused: set AGOS_EVAL_STAGING=1 to confirm this is a staging evaluation")
        for k in ("AGOS_EVAL_MODEL", "AGOS_EVAL_API_KEY"):
            if not env.get(k):
                raise Refused(f"refused: {k} is required for --model real")
        prod = [k for k in PROD_CREDENTIALS if env.get(k)]
        if prod:
            raise Refused(f"refused: production credentials in the environment ({', '.join(prod)}); a staging "
                          "evaluation runs without them")
        if MARKER_ENV in env:  # present at all, even empty: the path is fixed and the variable is refused
            raise Refused(f"refused: {MARKER_ENV} is set; the staging marker path is fixed at {MARKER_PATH}")
        why = marker_problem(MARKER_PATH, lstat)
        if why:
            raise Refused("refused: " + why)
        try:
            content = read(MARKER_PATH).strip()
        except OSError:
            raise Refused(f"refused: the staging marker at {MARKER_PATH} cannot be read") from None
        want = f"agos-staging {hostname()}"
        if content != want:
            raise Refused(f"refused: the staging marker at {MARKER_PATH} is not for this host (want `{want}`)")
        direct = [k for k in DIRECT_VERIFIER if k in env]
        if direct:
            raise Refused(f"refused: {', '.join(direct)} set; the verifier of an evaluation is configured in "
                          "AGOS_EVAL_VERIFIER_* only")
        for k in ("AGOS_EVAL_VERIFIER_BASE_URL", "AGOS_EVAL_VERIFIER_MODEL", "AGOS_EVAL_VERIFIER_API_KEY"):
            if not (env.get(k) or "").strip():
                raise Refused(f"refused: {k} is required for --model real (a verifier of another vendor)")
        if not env["AGOS_EVAL_VERIFIER_BASE_URL"].strip().startswith("https://"):
            raise Refused("refused: AGOS_EVAL_VERIFIER_BASE_URL must be https")
    o = str(out.resolve())
    if o == "/data" or o.startswith("/data/") or o.startswith("/opt/agos-project"):
        raise Refused("refused: the output directory is inside a production data path")


def select(only: str) -> tuple[list[dict], bool]:
    """The cases to run. Unknown names are refused (a typo must not become an empty, 'passing' evaluation)."""
    names = {x.strip() for x in only.split(",") if x.strip()}
    known = {c["role"] for c in ROLE_CASES} | {"multi"}
    bad = sorted(names - known)
    if bad:
        raise Refused(f"refused: unknown case(s) in --only: {', '.join(bad)} (known: {', '.join(sorted(known))})")
    roles = [c for c in ROLE_CASES if not names or c["role"] in names]
    multi = not names or "multi" in names
    if not roles and not multi:
        raise Refused("refused: no case selected")
    return roles, multi


def isolate(state: Path, model: str = "real") -> None:
    for k in STRIP:
        os.environ.pop(k, None)
    if model == "real":  # the reviewer, from its evaluation variables only (guard refused AGOS_VERIFIER_* set directly)
        for src, dst in VERIFIER_ENV.items():
            v = (os.environ.get(src) or "").strip()
            if v:
                os.environ[dst] = v
    os.environ["AGOS_VAULT_PATH"] = str(state / "vault" / "vault.json")
    os.environ["AGOS_EFFECTS_PATH"] = str(state / "effects" / "run_effects.sqlite3")
    os.environ.setdefault("AGOS_BYOK_KEK", os.urandom(24).hex())
    # AUDIT_24 G-M3: a staging name makes the orchestrator refuse a reviewer that is not independent. The real model
    # runs under it; the scripted self-test (the scripted model reviews itself by design, plumbing only) does not.
    os.environ["AGOS_ENV"] = "staging-eval" if model == "real" else "eval-selftest"
    (state / "vault").mkdir(parents=True, exist_ok=True)


# The nine roles, one task each, with deterministic checks on the task's own output. `tool_any`: at least one
# receipt of one of these tools must exist (proof the agent really used a tool, not that it said so).
ROLE_CASES = [
    {"role": "researcher", "goal": "ابحث في الويب عن السنة التي تأسست فيها جامعة الملك عبدالعزيز في جدة، واذكر رابط المصدر الذي قرأته.",
     "checks": {"contains_any": ["1967", "1387"], "has_url": True, "tool_any": ["web_search", "fetch_url", "research_sources"]}},
    {"role": "analyst", "goal": "احسب بدقة: 15% من 2400 ريال، ثم أضف إليها 360 ريالًا. أعطِ الناتج النهائي رقمًا واحدًا.",
     "checks": {"contains_any": ["720"], "tool_any": ["calculate", "run_python"]}},
    {"role": "coder", "goal": "اكتب دالة Python اسمها is_palindrome تعيد True إذا كان النص يُقرأ من الجهتين بالمثل، واختبرها بتشغيلها على 'level' و'abc'.",
     "checks": {"contains_any": ["def is_palindrome"], "tool_any": ["run_python", "run_shell"], "needs_exec": True}},
    {"role": "writer", "goal": "اكتب رسالة شكر قصيرة (أقل من 80 كلمة) لعميل اسمه سالم على شرائه المتكرر من متجرنا.",
     "checks": {"contains_any": ["سالم"], "max_words": 120}},
    {"role": "strategist", "goal": "اقترح ثلاث توصيات عملية مرقّمة لزيادة مبيعات مقهى صغير في جدة خلال الصيف.",
     "checks": {"min_list_items": 3}},
    {"role": "teacher", "goal": "اشرح نظرية فيثاغورس خطوة بخطوة بمثال المثلث 3 و4 و5، وأظهر أن 9 + 16 = 25.",
     "checks": {"contains_all": ["25"], "contains_any": ["فيثاغورس", "Pythagor"]}},
    {"role": "designer", "goal": "اكتب مواصفات صفحة تسجيل دخول لتطبيق جوال: الحقول، رسائل الخطأ، وحالات الحقول.",
     "checks": {"contains_any": ["كلمة المرور", "password", "Password"]}},
    {"role": "translator", "goal": "ترجم إلى الإنجليزية بدقة: «المملكة العربية السعودية دولة في شبه الجزيرة العربية».",
     "checks": {"contains_any": ["Saudi Arabia"], "contains_any_2": ["Arabian Peninsula", "Arabian peninsula"]}},
    {"role": "calculator", "goal": "احسب بدقة: ما هي 15% من 2400 ريال؟ أعطِ الناتج رقمًا واحدًا، ثم اذكر ناتج قاعدة 72 لمعدل 6%.",
     "checks": {"contains_all": ["360", "12"], "tool_all": ["percentage_calculator", "rule_of_72"]}},
    {"role": "assistant", "goal": "كم عدد أيام الأسبوع؟ أجب بإيجاز.",
     "checks": {"contains_any": ["7", "٧", "سبعة", "سبع"]}},
]
MULTI_CASE = {
    "goal": "مقهى في جدة تكلفة الكوب عليه 5 ريالات ويريد هامش ربح 40% فوق التكلفة. احسب سعر البيع بدقة، "
            "ثم اكتب رسالة قصيرة للعملاء تعلن السعر الجديد.",
    "checks": {"contains_any": ["7"], "min_tasks": 2, "tool_any": ["calculate", "run_python"], "verifier": True},
}


FAIL_EVENTS = ("agent_error", "run_error", "research_error", "memory_error", "gate_refused", "inspector_halt",
               "receipts_broken", "task_skipped", "retries_stopped", "run_paused", "run_interrupted", "run_cancelled")


def _words(s: str) -> int:
    return len(re.findall(r"\S+", s or ""))


def check(spec: dict, text: str, run: dict, can_exec: bool) -> dict:
    """Deterministic checks. Each is pass / fail / not_run with the reason; nothing is inferred from the model."""
    out, rec = {}, run.get("receipts") or []
    used = sorted({r.get("tool") for r in rec if r.get("tool") and r.get("ok")})
    for key, want in spec.items():
        if key == "needs_exec":
            continue
        if key == "tool_any" and spec.get("needs_exec") and not can_exec:
            out[key] = {"result": "not_run", "why": "code execution is disabled (ALLOW_CODE_EXEC!=1)"}
            continue
        if key.startswith("contains_any"):
            ok = any(w in text for w in want)
        elif key == "contains_all":
            ok = all(w in text for w in want)
        elif key == "has_url":
            ok = bool(re.search(r"https?://\S+", text))
        elif key == "max_words":
            ok = _words(text) <= want
        elif key == "min_list_items":
            ok = len(re.findall(r"(?m)^\s*(?:\d+[.)\-]|[-*•])\s+\S", text)) >= want
        elif key == "tool_any":
            ok = bool(set(want) & set(used))
        elif key == "tool_all":  # every named tool has a successful receipt; no other tool stands in for one of them
            ok = set(want) <= set(used)
        elif key == "min_tasks":
            ok = len(run.get("tasks") or {}) >= want
        elif key == "verifier":  # the verifier reviewed every task and its last verdict on each is a pass
            last: dict = {}
            for e in run.get("events") or []:
                if e.get("type") == "verified" and e.get("task"):
                    last[e["task"]] = e
            tasks = list((run.get("tasks") or {}).keys())
            ok = bool(last) and all(t in last and last[t].get("pass") is True for t in tasks)
        else:  # a check the harness does not know is a harness bug, never a silent pass or skip
            out[key] = {"result": "fail", "why": "unknown check"}
            continue
        out[key] = {"result": "pass" if ok else "fail", "want": want}
    return out


def _positive_int(v) -> bool:
    return type(v) is int and v >= 1  # bool is a subclass of int: excluded by the exact type check


def case_verdict(c: dict) -> dict:
    """PASS / FAIL / INCOMPLETE for one case, with every reason. Status, error, failure events, task states and the
    receipt chain count, not only the content checks."""
    why = []
    if c.get("error"):
        why.append(f"error: {c['error']}")
    if c.get("status") != "done":
        why.append(f"run status {c.get('status')!r}, not 'done'")
    bad_tasks = [k for k, t in (c.get("tasks") or {}).items() if t.get("status") != "done"]
    if bad_tasks:
        why.append(f"tasks not done: {', '.join(bad_tasks)}")
    if not c.get("tasks"):
        why.append("no task ran")
    if c.get("failures"):
        why.append("failure events: " + ", ".join(sorted({str(e.get("type")) for e in c["failures"]})))
    summ = (c.get("receipts") or {}).get("summary")
    if not isinstance(summ, dict):  # no ledger, or no summary of it: no evidence the chain is intact
        why.append("no receipt ledger summary")
    elif summ.get("chain_ok") is not True:  # False, None or absent: only a positive verification counts
        why.append(f"receipt chain not verified (chain_ok={summ.get('chain_ok')!r})")
    elif not _positive_int(summ.get("count")):  # a real count of at least one receipt; never -1, "1", 0.5, True
        why.append(f"no valid receipt count (count={summ.get('count')!r})")
    failed = [k for k, v in (c.get("checks") or {}).items() if v["result"] == "fail"]
    if failed:
        why.append("checks failed: " + ", ".join(failed))
    not_run = [k for k, v in (c.get("checks") or {}).items() if v["result"] == "not_run"]
    if why:
        return {"verdict": "FAIL", "why": why + ([f"checks not run: {', '.join(not_run)}"] if not_run else [])}
    if not_run:
        return {"verdict": "INCOMPLETE", "why": [f"checks not run: {', '.join(not_run)}"]}
    return {"verdict": "PASS", "why": []}


def overall(cases: list[dict]) -> str:
    if not cases:
        return "INCOMPLETE"
    v = [c["verdict"]["verdict"] for c in cases]
    return "FAIL" if "FAIL" in v else "INCOMPLETE" if "INCOMPLETE" in v else "PASS"


EXIT = {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}


async def _offline_search(query):  # the shape of tools.search_results: (results, source label, error)
    return [], "offline", "offline: scripted self-test"


def scripted_model(case_role: str | None):
    """A deterministic model for the harness self-test. Its outputs are canned; they prove only the plumbing."""
    from app import llm as llm_mod

    canned = {"researcher": "تأسست الجامعة عام 1967 (المصدر: https://www.kau.edu.sa/)", "analyst": "الناتج 720",
              "coder": "def is_palindrome(s):\n    return s == s[::-1]", "writer": "شكرًا يا سالم على ثقتك المتكررة بمتجرنا.",
              "strategist": "1. عروض مثلجة\n2. ساعات مسائية\n3. توصيل", "teacher": "نظرية فيثاغورس: 9 + 16 = 25",
              "designer": "الحقول: البريد وكلمة المرور", "translator": "Saudi Arabia is a country in the Arabian Peninsula.",
              "assistant": "7 أيام", "calculator": "الناتج 360، وقاعدة 72 لمعدل 6% = 12 سنة"}

    class Scripted:
        def __init__(self):
            self.usage = llm_mod.Usage()
            self.cfg_public = {"provider": "scripted", "model": "scripted", "base_url": ""}

        async def chat(self, messages, temperature=0.3, max_tokens=2000):
            self.usage.calls += 1
            sys_ = messages[0]["content"]
            if sys_.startswith("أنت المنسق الرئيسي"):
                return json.dumps({"simple": False, "summary": "s", "tasks": [
                    {"id": "t1", "title": "حساب السعر", "role": "analyst", "instructions": "احسب", "acceptance": "رقم",
                     "depends_on": [], "decompose": False},
                    {"id": "t2", "title": "رسالة", "role": "writer", "instructions": "اكتب", "acceptance": "رسالة",
                     "depends_on": ["t1"], "decompose": False}]}, ensure_ascii=False)
            if sys_.startswith("أنت مدقق"):
                return json.dumps({"pass": True, "score": 8, "issues": []})
            if sys_.startswith("أنت المنسق. اجمع"):
                return "السعر 7 ريالات."
            from app.agents import ROLES
            role = case_role or next((r.id for r in ROLES.values() if r.name in sys_[:600]), None)
            if role == "calculator" and len(messages) <= 4:  # step 1 and 2: the two Jellykit tools, through the registry
                step = (len(messages) - 2) // 2
                call = (["percentage_calculator", {"value": "2400", "percent": "15"}], ["rule_of_72", {"rate": "6"}])[step]
                return json.dumps({"action": "tool", "tool": call[0], "input": call[1], "why": "حساب"})
            if role == "analyst" and len(messages) <= 2:  # first step: really call the calculator through the registry
                return json.dumps({"action": "tool", "tool": "calculate", "input": {"expression": "5*1.4"}, "why": "حساب"})
            return json.dumps({"action": "final", "output": canned.get(role or "", "ناتج"), "confidence": 0.9}, ensure_ascii=False)

        async def chat_json(self, messages, temperature=0.2, max_tokens=2000):
            return llm_mod.extract_json(await self.chat(messages, temperature, max_tokens))

        async def close(self):
            pass
    return Scripted()


class PinnedPlan:
    """The real model for everything except the planner, which gets a fixed one-task plan for the role under test
    (so the case measures that role; planning and delegation are measured by the multi-agent case)."""

    def __init__(self, inner, role: str, goal: str):
        self.inner, self.usage = inner, inner.usage
        # AUDIT_24 G-M3: the orchestrator's reviewer rule holds in staging, and reviewer_independent reads `cfg`;
        # without it every pinned role case counted as reviewed by a model of unknown vendor and was refused
        self.cfg = getattr(inner, "cfg", None)
        self.plan = {"simple": False, "summary": goal[:80], "tasks": [
            {"id": "t1", "title": goal[:60], "role": role, "instructions": goal, "acceptance": "يحقق المطلوب كاملًا",
             "depends_on": [], "decompose": False}]}

    async def chat(self, messages, temperature=0.3, max_tokens=2000):
        if messages[0]["content"].startswith("أنت المنسق الرئيسي"):
            return json.dumps(self.plan, ensure_ascii=False)
        return await self.inner.chat(messages, temperature, max_tokens)

    async def chat_json(self, messages, temperature=0.2, max_tokens=2000):
        from app.llm import extract_json
        return extract_json(await self.chat(messages, temperature, max_tokens))

    async def close(self):
        await self.inner.close()

    def __getattr__(self, k):
        return getattr(self.inner, k)


def real_model():
    from app.llm import LLM, LLMConfig
    cfg = LLMConfig("byok", (os.environ.get("AGOS_EVAL_BASE_URL") or "https://openrouter.ai/api/v1").rstrip("/"),
                    os.environ["AGOS_EVAL_MODEL"], os.environ["AGOS_EVAL_API_KEY"], concurrency=4)
    m = LLM(cfg)
    m.cfg_public = cfg.public()
    return m


async def reviewer(model: str, make) -> dict:
    """The verifier a run is reviewed by. A real-model run needs one of another vendor than the agents' model; a
    missing or same-vendor verifier is refused before any case runs (exit 3), never reported as a passing review."""
    if model != "real":
        return {"config": None, "independent": False,
                "note": "scripted self-test: the verifier is the scripted model itself (plumbing only)"}
    from app.orchestrator import reviewer_independent, verifier_llm
    vl = verifier_llm()
    if vl is None:
        raise Refused("refused: no verifier configured (AGOS_EVAL_VERIFIER_BASE_URL / _MODEL)")
    llm = make(None)
    try:
        independent = reviewer_independent(llm, vl)
    finally:
        await llm.close()
    if not independent:
        raise Refused(f"refused: the verifier `{vl.cfg.model}` is not independent of the agents' model "
                      f"`{llm.cfg.model}` (same vendor or family, a model router, or an unknown vendor)")
    return {"config": vl.cfg.public(), "independent": True}


async def run_case(make, goal: str, role: str | None, spec: dict, can_exec: bool, timeout: float) -> dict:
    from app.orchestrator import Orchestrator, Run
    inner = make(role)
    llm = PinnedPlan(inner, role, goal) if role else inner
    run = Run(goal=goal, llm_public=dict(inner.cfg_public), can_exec=can_exec, clarify=False, max_agents=8)
    t0, err = time.time(), None
    try:
        await asyncio.wait_for(Orchestrator(run, llm).execute(), timeout)
    except Exception as e:  # noqa: BLE001 - recorded as the case's failure, never hidden
        err = f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        await llm.close()
    full = run.full()
    task_out = "\n\n".join(str(t.get("output") or "") for t in full["tasks"].values())
    text = (task_out if role else "") + "\n\n" + str(full.get("result") or "")
    led = run._ledger
    verdicts = {}
    for e in full["events"]:  # the verifier's verdict per task (last attempt wins), from its own event
        if e.get("type") == "verified" and e.get("task"):
            verdicts[e["task"]] = {k: e.get(k) for k in ("pass", "score", "issues", "agent")}
    return {
        "role": role or "multi-agent", "plan": "pinned (one task, this role)" if role else "real planner",
        "input": {"goal": goal}, "status": full["status"], "error": err or full.get("error"),
        "seconds": round(time.time() - t0, 1), "usage": full.get("usage"),
        "tasks": {k: {"role": t.get("role"), "status": t.get("status"), "verdict": verdicts.get(k),
                      "output": str(t.get("output") or "")[:4000]} for k, t in full["tasks"].items()},
        "result": str(full.get("result") or "")[:8000], "final_verdict": full.get("verdict"),
        "tool_calls": [{k: e.get(k) for k in ("agent", "tool", "input", "why")} for e in full["events"]
                       if e.get("type") == "tool_call"][:50],
        "tool_results": [{k: e.get(k) for k in ("agent", "tool", "preview", "status")} for e in full["events"]
                         if e.get("type") == "tool_result"][:50],
        "failures": [e for e in full["events"] if e.get("type") in FAIL_EVENTS][:50],
        "timeline": [[e.get("t"), e.get("type"), e.get("task") or e.get("agent") or ""] for e in full["events"]][:400],
        "receipts": {"summary": led.summary() if led else None, "items": full.get("receipts")},
        "checks": check(spec, text, full, can_exec),
    }


def scrub(obj, secrets: list[str]):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    for v in secrets:
        if v and len(v) >= 8:
            s = s.replace(v, "[REDACTED]")
    return json.loads(s)


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", choices=("scripted", "real"), required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="", help="comma-separated roles, or 'multi'")
    ap.add_argument("--timeout", type=float, default=600.0)
    a = ap.parse_args(argv)
    out = Path(a.out)
    guard(a.model, out)
    roles, multi = select(a.only)
    secrets = [os.environ.get(k, "") for k in SECRET_ENV]
    state = Path(tempfile.mkdtemp(prefix="agos-eval-state-"))
    isolate(state, a.model)
    sys.path.insert(0, str(ROOT))
    from app import store, tools  # noqa: F401  (imported after isolation: no database URL can be picked up)
    assert not store.URL, "isolation failed: a database URL is still configured"
    can_exec = os.environ.get("ALLOW_CODE_EXEC") == "1"
    from app.research import manager
    offline = a.model == "scripted"
    if offline:  # the self-test is the plumbing only: no search provider and no research manager (as tests/conftest.py)
        async def _none(query):
            return []
        manager.ENABLED = False
        tools.AUTO_READ = 0
        tools._gnews = _none
        tools._tavily = _none
        tools.search_results = _offline_search
    make = (lambda role: scripted_model(role)) if a.model == "scripted" else (lambda role: real_model())
    review = await reviewer(a.model, make)
    cases = []
    for c in roles:
        cases.append(await run_case(make, c["goal"], c["role"], c["checks"], can_exec, a.timeout))
    if multi:
        cases.append(await run_case(make, MULTI_CASE["goal"], None, MULTI_CASE["checks"], can_exec, a.timeout))
    for c in cases:
        c["verdict"] = case_verdict(c)
    probe = make(None)
    report = {"evidence": "scripted-model" if a.model == "scripted" else "real-model",
              "model": probe.cfg_public, "reviewer": review, "can_exec": can_exec,
              "network": "off (scripted self-test)" if offline else "live", "research_manager": manager.ENABLED, "state_dir": str(state),
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cases": cases,
              "totals": {k: sum(1 for c in cases for v in c["checks"].values() if v["result"] == k)
                         for k in ("pass", "fail", "not_run")},
              "verdict": overall(cases),
              "cases_by_verdict": {k: sum(1 for c in cases if c["verdict"]["verdict"] == k)
                                   for k in ("PASS", "FAIL", "INCOMPLETE")}}
    await probe.close()
    report = scrub(report, secrets)
    out.mkdir(parents=True, exist_ok=True)
    (out / "staging_eval.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"# AGOS staging evaluation ({report['evidence']})", "", f"model: `{report['model']}` · can_exec: {can_exec}", "",
             f"reviewer: `{review['config']}` · independent: {review['independent']}", "",
             f"**verdict: {report['verdict']}** · cases {report['cases_by_verdict']}", "",
             "| case | plan | status | verdict | checks (pass/fail/not_run) | receipts (chain ok) | seconds | why |",
             "|---|---|---|---|---|---|---|---|"]
    for c in cases:
        r = [v["result"] for v in c["checks"].values()]
        s = (c["receipts"]["summary"] or {})
        why = "; ".join(c["verdict"]["why"]).replace("|", "/")
        lines.append(f"| {c['role']} | {c['plan']} | {c['status']} | {c['verdict']['verdict']} "
                     f"| {r.count('pass')}/{r.count('fail')}/{r.count('not_run')} "
                     f"| {s.get('count', 0)} ({s.get('chain_ok')}) | {c['seconds']} | {why} |")
    (out / "staging_eval.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"evidence": report["evidence"], "verdict": report["verdict"], "totals": report["totals"],
                      "cases": report["cases_by_verdict"], "out": str(out)}, ensure_ascii=False))
    return EXIT[report["verdict"]]


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
