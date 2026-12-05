#!/usr/bin/env python3
"""Staging evaluation of AGOS with a real model: each of the nine roles alone, then one multi-agent run.

Evidence kinds are never mixed; every report names its kind in `evidence`:
  scripted-model : --model scripted, a deterministic scripted model (tests the harness, proves NOTHING about quality)
  real-model     : --model real, the model configured in AGOS_EVAL_BASE_URL / AGOS_EVAL_MODEL / AGOS_EVAL_API_KEY

Isolation (docs/STAGING_EVAL.md): runs in this process only, against a fresh temporary state directory; every
database/production variable (SUPABASE_*, DATABASE_URL, TELEGRAM_*, GOOGLE_*, WHATSAPP_*, OPENROUTER_API_KEY, ...)
is removed BEFORE the app is imported, so memory, runs, vault and the approval center are in-process and empty. No
Telegram, mail or WhatsApp credential exists in that vault, so no message can leave. Refuses to start when
AGOS_ENV=production, without AGOS_EVAL_STAGING=1 (real model), or when the output directory is inside /data.

Per case it records: the model's public configuration (never the key), the input (goal and, for role cases, the
pinned one-task plan), the output, every task's verifier verdict, the run's receipt ledger (hash chain checked),
the tool calls, failures, timings, and the deterministic checks. A check that cannot run is `not_run`, never pass.

  python scripts/staging_eval.py --model scripted --out /tmp/agos-eval            # harness self-test
  AGOS_EVAL_STAGING=1 AGOS_EVAL_MODEL=... AGOS_EVAL_API_KEY=... \\
      python scripts/staging_eval.py --model real --out /tmp/agos-eval              # staging, real model
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STRIP = ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_KEY", "DATABASE_URL", "POSTGRES_DSN", "AGOS_PG_DSN",
         "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN",
         "WHATSAPP_TOKEN", "WHATSAPP_PHONE_ID", "OPENROUTER_API_KEY", "TAVILY_API_KEY", "APP_ACCESS_CODE",
         "AGOS_API_KEY", "AGOS_ADMIN_CODE", "AGOS_VAULT_PATH", "AGOS_TOOLS_DIR", "AGOS_EFFECTS_PATH",
         "AGOS_REQUESTS_PATH", "MEMORY_TABLE")
SECRET_ENV = ("AGOS_EVAL_API_KEY",)


class Refused(SystemExit):
    pass


def guard(model: str, out: Path, env=os.environ) -> None:
    """Refuse anything that could touch production. Raised before the app is imported."""
    if (env.get("AGOS_ENV") or "").strip().lower() in ("prod", "production"):
        raise Refused("refused: AGOS_ENV is production; this harness runs on staging only")
    if model == "real":
        if env.get("AGOS_EVAL_STAGING") != "1":
            raise Refused("refused: set AGOS_EVAL_STAGING=1 to confirm this is a staging evaluation")
        for k in ("AGOS_EVAL_MODEL", "AGOS_EVAL_API_KEY"):
            if not env.get(k):
                raise Refused(f"refused: {k} is required for --model real")
    o = str(out.resolve())
    if o == "/data" or o.startswith("/data/") or o.startswith("/opt/agos-project"):
        raise Refused("refused: the output directory is inside a production data path")


def isolate(state: Path) -> None:
    for k in STRIP:
        os.environ.pop(k, None)
    os.environ["AGOS_VAULT_PATH"] = str(state / "vault" / "vault.json")
    os.environ["AGOS_EFFECTS_PATH"] = str(state / "effects" / "run_effects.sqlite3")
    os.environ.setdefault("AGOS_BYOK_KEK", os.urandom(24).hex())
    os.environ["AGOS_ENV"] = "staging-eval"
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
        elif key == "min_tasks":
            ok = len(run.get("tasks") or {}) >= want
        elif key == "verifier":  # the existing verifier really reviewed at least one task (its `verified` event)
            ok = any(e.get("type") == "verified" and e.get("score") is not None for e in run.get("events") or [])
        else:
            out[key] = {"result": "not_run", "why": "unknown check"}
            continue
        out[key] = {"result": "pass" if ok else "fail", "want": want}
    return out


async def _offline_search(query):  # the shape of tools.search_results: (results, source label, error)
    return [], "offline", "offline: scripted self-test"


def scripted_model(case_role: str | None):
    """A deterministic model for the harness self-test. Its outputs are canned; they prove only the plumbing."""
    from app import llm as llm_mod

    canned = {"researcher": "تأسست الجامعة عام 1967 (المصدر: https://www.kau.edu.sa/)", "analyst": "الناتج 720",
              "coder": "def is_palindrome(s):\n    return s == s[::-1]", "writer": "شكرًا يا سالم على ثقتك المتكررة بمتجرنا.",
              "strategist": "1. عروض مثلجة\n2. ساعات مسائية\n3. توصيل", "teacher": "نظرية فيثاغورس: 9 + 16 = 25",
              "designer": "الحقول: البريد وكلمة المرور", "translator": "Saudi Arabia is a country in the Arabian Peninsula.",
              "assistant": "7 أيام"}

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
    secrets = [os.environ.get(k, "") for k in SECRET_ENV]
    state = Path(tempfile.mkdtemp(prefix="agos-eval-state-"))
    isolate(state)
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
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    cases = []
    for c in ROLE_CASES:
        if not only or c["role"] in only:
            cases.append(await run_case(make, c["goal"], c["role"], c["checks"], can_exec, a.timeout))
    if not only or "multi" in only:
        cases.append(await run_case(make, MULTI_CASE["goal"], None, MULTI_CASE["checks"], can_exec, a.timeout))
    probe = make(None)
    report = {"evidence": "scripted-model" if a.model == "scripted" else "real-model",
              "model": probe.cfg_public, "can_exec": can_exec,
              "network": "off (scripted self-test)" if offline else "live", "research_manager": manager.ENABLED, "state_dir": str(state),
              "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cases": cases,
              "totals": {k: sum(1 for c in cases for v in c["checks"].values() if v["result"] == k)
                         for k in ("pass", "fail", "not_run")}}
    await probe.close()
    report = scrub(report, secrets)
    out.mkdir(parents=True, exist_ok=True)
    (out / "staging_eval.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    lines = [f"# AGOS staging evaluation ({report['evidence']})", "", f"model: `{report['model']}` · can_exec: {can_exec}", "",
             "| case | plan | status | checks (pass/fail/not_run) | receipts (chain ok) | seconds |", "|---|---|---|---|---|---|"]
    for c in cases:
        r = [v["result"] for v in c["checks"].values()]
        s = (c["receipts"]["summary"] or {})
        lines.append(f"| {c['role']} | {c['plan']} | {c['status']} | {r.count('pass')}/{r.count('fail')}/{r.count('not_run')} "
                     f"| {s.get('count', 0)} ({s.get('chain_ok')}) | {c['seconds']} |")
    (out / "staging_eval.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"evidence": report["evidence"], "totals": report["totals"], "out": str(out)}, ensure_ascii=False))
    return 0 if report["totals"]["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
