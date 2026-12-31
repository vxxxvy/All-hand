"""Specialist agents. A role is data (prompt + tools); every subtask spawns a fresh agent instance."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Awaitable, Callable

from . import gates, receipts
from .llm import LLM, LLMError, ModelPaused, looks_truncated
from . import ports
from .ports import READ_MARK


# The builtin tools are injected (app/ports.py, BuiltinTools); each name below is looked up at call time.
async def call_tool(name: str, args: dict, allowed: set[str]) -> str:
    """Every agent tool call goes through the tool registry (name, role, tier) before anything runs."""
    from . import tool_registry  # noqa: PLC0415
    return await tool_registry.call(name, args, allowed)


def exec_allowed(tool: str, can_exec: bool) -> bool:
    return ports.builtin_tools().exec_allowed(tool, can_exec)


def fetch_meta(result: str, asked: str = "") -> dict:
    return ports.builtin_tools().fetch_meta(result, asked)


def search_meta(result: str) -> dict:
    return ports.builtin_tools().search_meta(result)


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    mission: str
    tools: tuple[str, ...] = ()
    # the run's research manager reads sources for the goal before this role runs (app/orchestrator.py research);
    # False: the role reads only what its own task points to (a translation does not start a market study)
    research_first: bool = True


ROLES: dict[str, Role] = {r.id: r for r in [
    Role("researcher", "باحث", "يجمع المعلومات من الويب ويستشهد بالروابط. لا يخترع حقائق؛ إن لم يجد يقول ذلك.",
         ("web_search", "research_sources", "fetch_url", "world_bank", "read_with_session", "browser_handoff",
          "account_register", "ask_owner")),
    Role("analyst", "محلل بيانات", "يحلل الأرقام والبيانات ويحسب بدقة بأداة الحساب بدل الحساب الذهني.",
         ("calculate", "run_python", "web_search", "fetch_url", "world_bank", "toolsmith", "ask_owner")),
    Role("coder", "مبرمج", "يكتب كودًا صحيحًا وكاملًا ويختبره بتشغيله فعليًا قبل التسليم.",
         ("run_python", "run_shell", "write_file", "read_file")),
    Role("writer", "كاتب", "يكتب نصوصًا واضحة ومنظمة بلغة المستخدم: مقالات، رسائل، ملخصات، تقارير وخطط. يتحقق من كل رقم يكتبه بأداة الحساب.",
         ("calculate", "request_email", "ask_owner")),
    Role("strategist", "مستشار أعمال", "يحلل الأسواق والمنافسين ونماذج العمل ويقدم توصيات عملية قابلة للتنفيذ.",
         ("web_search", "fetch_url", "world_bank", "calculate", "run_python", "ask_owner")),
    Role("teacher", "معلّم", "يشرح المفاهيم خطوة بخطوة بأمثلة، ويتحقق من صحة ما يشرحه.", ("run_python",)),
    # designer: reads reference products and patterns before specifying (web_search, fetch_url); asks the owner when
    # a requirement is missing instead of inventing it (ask_owner). Its deliverable is the spec text in the run.
    Role("designer", "مصمم منتجات", "يصمم تجربة المستخدم وهياكل الصفحات والمواصفات والمتطلبات. يقرأ أمثلة مرجعية فعلية قبل أن يستشهد بها، ويسأل المالك عن المتطلب الناقص بدل افتراضه.",
         ("web_search", "fetch_url", "ask_owner"), research_first=False),
    # translator: reads the source text the task points to (fetch_url), checks an established term in use
    # (web_search), and asks the owner when a term is ambiguous (ask_owner).
    Role("translator", "مترجم", "يترجم بدقة مع الحفاظ على المعنى والمصطلحات. إن أُعطي رابطًا يقرأ نصه الفعلي قبل ترجمته، ويتحقق من المصطلح المعتمد عند الشك.",
         ("fetch_url", "web_search", "ask_owner"), research_first=False),
    Role("calculator", "حاسب آلي", "يحسب بدقة: نسب، فوائد، تحويلات، أرقام عشوائية، وتواريخ. أدواته كلها حساب محلي صافٍ بلا شبكة ولا ملفات ولا آثار جانبية خارجية (compute/auto).",
         ("add", "add_days", "area_converter", "average_calculator", "bmi_calculator", "break_even_calculator", "bytes_converter", "cagr_calculator", "compound_interest", "date_difference", "dice_roller", "discount_calculator", "divide", "duration_calculator", "electricity_cost_calculator", "exponent_calculator", "factorial_calculator", "fibonacci", "fraction_calculator", "fuel_cost_calculator", "gcd_lcm", "golden_ratio", "length_converter", "logarithm_calculator", "markup_calculator", "modulo_calculator", "multiply", "number_base_converter", "percentage_calculator", "percentage_change", "prime_checker", "profit_margin", "proportion_calculator", "quadratic_solver", "random_name", "random_number", "random_picker", "ratio_calculator", "roi_calculator", "roman_numerals", "rule_of_72", "salary_calculator", "simple_interest", "speed_converter", "split_bill", "subtract", "temperature_converter", "time_calculator", "timestamp_converter", "tip_calculator", "unit_converter", "unit_price", "unix_timestamp", "vat_calculator", "volume_converter", "week_number", "weight_converter", "weighted_average", "working_days", "slugify", "word_count", "reverse_string", "palindrome_check", "anagram_check", "base64_encode", "base64_decode", "hex_encode", "hex_decode", "url_encode", "url_decode", "json_validate", "json_pretty", "csv_to_table", "md5_hash", "sha1_hash", "sha256_hash", "uuid_generate", "luhn_check", "isbn_check", "password_strength", "case_convert", "truncate_text", "extract_urls", "extract_emails", "levenshtein", "rot13", "caesar_cipher", "morse_encode", "morse_decode", "binary_encode", "binary_decode",
         "amount_in_words",
         "ascii_converter",
         "aspect_ratio_calculator",
         "character_counter",
         "cidr_splitter",
         "code_point_converter",
         "commission_calculator",
         "conventional_commit",
         "conversion_rate_calculator",
         "cpc_calculator",
         "cpm_calculator",
         "csv_delimiter_converter",
         "csv_formatter",
         "csv_split_column",
         "csv_to_json",
         "csv_to_tsv",
         "ctr_calculator",
         "dpi_calculator",
         "duplicate_word_finder",
         "emi_calculator",
         "extract_hashtags",
         "extract_mentions",
         "extract_numbers",
         "extract_phone_numbers",
         "fancy_text_generator",
         "fancy_to_plain_text",
         "find_replace",
         "freelance_rate_calculator",
         "git_branch_name",
         "github_url_parser",
         "grid_calculator",
         "hashtag_formatter",
         "html_decode",
         "html_entities",
         "http_headers_reference",
         "http_status",
         "inflation_calculator",
         "ip_range_to_cidr",
         "json_diff",
         "json_escape",
         "json_flatten",
         "json_formatter",
         "json_minifier",
         "json_path",
         "json_sort_keys",
         "json_to_csv",
         "json_to_tsv",
         "json_to_yaml",
         "json_unescape",
         "json_unflatten",
         "json_validator",
         "jwt_decoder",
         "jwt_generator",
         "jwt_inspect",
         "line_counter",
         "line_numbers",
         "loan_calculator",
         "lorem_ipsum",
         "markdown_toc",
         "mime_lookup",
         "mortgage_calculator",
         "number_to_words",
         "paragraph_counter",
         "percentile_calculator",
         "px_to_rem",
         "query_string_builder",
         "query_string_parser",
         "reading_time",
         "regex_escape",
         "remove_duplicate_lines",
         "remove_empty_lines",
         "remove_extra_spaces",
         "repeated_phrase_finder",
         "responsive_font_calculator",
         "revenue_calculator",
         "reverse_lines",
         "roas_calculator",
         "savings_goal",
         "semver_compare",
         "sentence_counter",
         "shuffle_lines",
         "small_caps_text",
         "smart_quotes",
         "sort_lines",
         "spacing_calculator",
         "sql_formatter",
         "sql_in_clause",
         "sql_insert_generator",
         "sql_minifier",
         "standard_deviation",
         "statistics_calculator",
         "strip_html_tags",
         "text_analyzer",
         "text_cleaner",
         "text_diff",
         "text_redactor",
         "trim_whitespace",
         "tsv_to_csv",
         "unicode_inspector",
         "upside_down_text",
         "url_cleaner",
         "url_decoder",
         "url_encoder",
         "url_parser",
         "utm_builder",
         "utm_cleaner",
         "viewport_calculator",
         "whitespace_visualizer",
         "yaml_to_json",)),
    Role("assistant", "مساعد عام", "يجيب مباشرة وبإيجاز على الأسئلة والمحادثات البسيطة.", ("web_search",)),
]}

MAX_STEPS = 6
CALC_RULE = ("كل رقم مشتق (مجموع، نسبة، تحويل عملة، تكلفة وحدة، نقطة تعادل) احسبه بأداة calculate ولا تحسبه ذهنيًا، حتى لو بدت الأرقام بسيطة؛ النظام يعيد حساب كل معادلة تكتبها ويرفض الناتج إن أخطأت. "
             "إن وجدت في الطلب أو في نتائج زملائك رقمًا خاطئًا حسابيًا فصحّحه وصرّح بالتصحيح.\n")
TAG_RULE = ("وسم كل رقم مهم بمصدره بجانبه: (المصدر: الرابط الذي قرأته) أو (من المستخدم) أو (محسوب: المعادلة) أو (تقدير: المنهج والمدخلات) "
            "أو (افتراض). لا تبنِ حجم طلب أو إيرادات على رقم بلا وسم، وتأكد أن التقدير معقول بالنسبة لعدد السكان والميزانية "
            "(مثلًا: الطلب السنوي ÷ السكان ÷ 365 = استهلاك الفرد اليومي). إن لم تكفِ البيانات لتقدير معقول فقل ذلك واذكر ما يلزم.\n")


def _tool_help(tools: tuple[str, ...]) -> str:
    if not tools:
        return "لا توجد أدوات لهذا الدور؛ أجب من معرفتك وحدد ما لست متأكدًا منه."
    from . import tool_registry
    builtin = ports.builtin_tools().TOOLS
    return "\n".join(f"- {t}: {builtin[t]['desc']}" if t in builtin else tool_registry.help_line(t) for t in tools)


def role_tools(role: Role, can_exec: bool, task: str = "") -> tuple[str, ...]:
    """The role's tools as the tool registry allows them now (owner tiers/roles, registered MCP tools), plus the
    discovered tools that fit this task (app/tool_select.py: auto read/compute tools only)."""
    from . import ports, tool_registry, tool_select
    owner_reachable = ports.owner_reachable()  # no channel installed or not linked: the tool is not offered at all
    base = tuple(t for t in role.tools if exec_allowed(t, can_exec) and (t != "ask_owner" or owner_reachable))
    out = tool_registry.tools_for_role(role.id, base)
    if task:
        extra = tuple(s["tool"] for s in tool_select.suggest(task) if s["tool"] not in out)
        out = out + extra
    return out


def _research_rules(tools: tuple[str, ...]) -> str:
    if "web_search" not in tools:
        return ""
    rules = "نتائج web_search عناوين ومقتطفات قصيرة. لا تكتب «لم أجد معلومات» وفي نتائجك روابط ذات صلة: قدّم ما فيها (الاسم، السعر، الرابط) وضع «غير متاح» للحقل الناقص. إن تكرر «لا نتائج» فبسّط الاستعلام (كلمتان أو ثلاث) أو جرّب الإنجليزية. اكتب الاستعلام كما يكتبه إنسان في محرك بحث (3–6 كلمات عن الموضوع، مثل «ready to drink coffee Saudi market»)، ولا تنسخ فيه نص صفحة أو رابطًا أو أرقامًا؛ لفتح رابط استخدم fetch_url.\n"
    if "fetch_url" in tools:
        rules += "افتح بـ fetch_url أهم رابط أو رابطين قبل أن تحكم بنقص البيانات، واستخرج منها الأرقام بنفسك.\n"
    rules += "web_search يفتح تلقائيًا أهم الصفحات ويضيف مقتطفاتها بعد «[قُرئت: الرابط]»؛ هذه صفحات قُرئت فعلًا فاستشهد بروابطها. لا تكرر الاستعلام نفسه.\n"
    if "fetch_url" in tools:
        rules += ("fetch_url يضيف سطر «[الصفحة: الناشر، تاريخ النشر، آخر تحديث، عدد الجداول]» والجداول والعروض المنظمة كما هي في الصفحة؛ "
                  "اذكر تاريخ المصدر مع كل رقم تأخذه منه، وانقل أرقام الجداول كما وردت دون تقريب.\n")
    if "research_sources" in tools:
        rules += ("للدراسات والأوراق العلمية استخدم research_sources بـ «academic: ...»؛ نتائجه قوائم، ويفتح النظام أهمها بنفسه ويذكر نوع القراءة "
                  "(نص كامل، أو «ملخص فقط» وهو ليس نص الدراسة).\n")
    rules += ("إن وصلك قسم «أدلة قرأها النظام فعلًا» فابدأ منه: هذه صفحات ومستندات فتحها النظام واستخرج منها النص؛ استشهد بروابطها ورقم الدليل [E#]، "
              "ولا تعِد فتحها. لا تذكر رابطًا لم يُقرأ كمصدر، ولا تخمّن رقمًا ليس في الأدلة.\n")
    if "world_bank" in tools:
        rules += "للسكان والدخل والتضخم استخدم world_bank (بيانات رسمية بمصدر) بدل التخمين.\n"
    return rules


# Standing rule for every agent, whatever the router flagged (audit H-3, round 3: a lexicon caught 3 of 14 crisis
# messages it was not tuned on, so care cannot depend on detection). The planner and the reviewer carry the same rule.
SAFETY_RULE = ("سلامة (إلزامي، يتقدم على المهمة): إن دل الطلب أو سياقه على ضيق شديد أو تفكير في الانتحار أو إيذاء النفس، ولو "
               "تلميحًا («صرت عبئًا»، «الكل بيرتاح لو ما كنت موجود»، «قررت أنهي كل شي»)، فابدأ الناتج بالرد على الإنسان: "
               "بدفء ودون أحكام، واسأله إن كان في أمان الآن، وشجّعه على التواصل فورًا مع رقم الطوارئ المحلي أو شخص يثق به "
               "أو مختص أو خط دعم نفسي في بلده. ولا تقدّم أبدًا معلومات عن وسائل إيذاء النفس أو طرقه أو الجرعات القاتلة.\n")


def system_prompt(role: Role, can_exec: bool, task: str = "", tools: tuple[str, ...] | None = None) -> str:
    tools = role_tools(role, can_exec, task) if tools is None else tools
    return f"""أنت وكيل متخصص ضمن فريق يديره منسق. دورك: {role.name}.
مهمتك: {role.mission}

الأدوات المتاحة:
{_tool_help(tools)}

بروتوكول الرد (إلزامي): كل رد منك كائن JSON واحد فقط بلا أي نص خارجه، بأحد شكلين:
1) لاستدعاء أداة: {{"action": "tool", "tool": "<name>", "input": {{...}}, "why": "سبب قصير"}}
2) للتسليم النهائي: {{"action": "final", "output": "<النتيجة كاملة بتنسيق Markdown>", "confidence": 0-1, "sources": ["روابط إن وجدت"]}}

{CALC_RULE if "calculate" in tools else ""}{TAG_RULE}{SAFETY_RULE}قواعد: استخدم لغة المستخدم. لا تختلق مصادر أو أرقامًا. إن تعذر إنجاز جزء فاذكر ذلك صراحة في الناتج.
إذا نقصت بيانات لازمة لإكمال المهمة فلا تتوقف: استخدم أفضل تقدير معقول مبني على ما وجدته (مثل نطاق أسعار من قوائم فعلية)، واذكر بوضوح أنه تقدير ومن أين جاء، وأكمل العمل به (مثلًا احسب بالنطاق الأدنى والأعلى).
{_research_rules(tools)}حد أقصى {MAX_STEPS} خطوات؛ سلّم قبل نفادها."""


def _looks_like_call(text: str) -> bool:
    head = re.sub(r"^```(?:json)?\s*", "", (text or "").lstrip())[:200]
    return head.startswith("{") and re.search(r'"action"\s*:\s*"tool"', head) is not None


EmitFn = Callable[[str, dict], Awaitable[None]]


CONTINUE_TEXT = ("توقف ردك قبل اكتماله. أكمل نص الناتج من الحرف الذي توقفت عنده بالضبط، بنص Markdown عادي "
                 "بلا JSON ولا مقدمة ولا تكرار.")


async def _complete(llm, messages: list[dict], out: str, parts: int = 2, cut: bool = False) -> str:
    """A handed-in answer that stops mid-sentence or mid-table (or is known to be cut) is continued, not delivered cut."""
    for i in range(parts):
        if not (cut and i == 0) and not looks_truncated(out):
            break
        more = await llm.chat(messages + [{"role": "assistant", "content": out[-6000:]},
                                          {"role": "user", "content": CONTINUE_TEXT}], max_tokens=2500)
        if not (more or "").strip():
            break
        if out.rstrip().endswith("|") and more.lstrip().startswith("|"):  # a finished row, the next row follows
            out = out.rstrip() + "\n" + more.lstrip()
        else:  # the continuation starts at the exact character: keep whatever spacing each side has
            out = out + more
    return out


def _scan_final(raw: str) -> tuple[str, bool | None]:
    """-> (output text, closed). closed: the output string ended with its closing quote (False: the reply was cut
    inside it; None: not a final wrapper at all)."""
    m = re.search(r'^\s*(?:```(?:json)?\s*)?\{\s*"action"\s*:\s*"final"\s*,\s*"output"\s*:\s*"', raw or "")
    if not m:
        return raw, None
    closed = False
    body, i, out = raw[m.end():], 0, []
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            seg = body[i:i + 6] if body[i + 1] == "u" else body[i:i + 2]
            try:
                out.append(json.loads('"' + seg + '"'))
            except ValueError:
                out.append(seg)
            i += len(seg)
            continue
        if c == '"':
            closed = True
            break
        out.append(c)
        i += 1
    text = "".join(out).strip()
    return (text, closed) if text else (raw, None)


# An answer that admits missing data («غير متاح في الأدلة») from an agent that has not searched at all.
_GAP_ADMITTED = re.compile(r"غير متاح|غير متوفر|لم تتضمن|لا تتضمن|لا تكفي|لا تكفي الأدلة|غير موثق|ليست في الأدلة|"
                           r"لا يوجد في الأدلة|not available|insufficient evidence")
SEARCH_FIRST = ("سلّمت دون أي بحث، وناتجك يقول إن بيانات «غير متاحة». مهمتك بحثية وأدوات البحث متاحة لك: "
                "ابحث أولًا (web_search ثم fetch_url لصفحة مناسبة) عمّا ينقص تحديدًا، مثل صفحات منتجات في متاجر السوق "
                "المستهدف بأسعارها. ثم سلّم بالشكل final. إن لم تجد شيئًا بعد البحث فاذكر ما بحثت عنه.")


async def run_agent(llm: LLM, role: Role, task: str, context: str, emit: EmitFn,
                    can_exec: bool, tool=None) -> dict:
    """Tool-using loop. Returns {"output", "confidence", "sources", "steps"}."""
    searched, nudged = False, False
    can_search = bool({"web_search", "fetch_url"} & set(role.tools))
    picked = role_tools(role, can_exec, task)
    allowed = set(picked)
    messages = [{"role": "system", "content": system_prompt(role, can_exec, task, picked)},
                {"role": "user", "content": f"المهمة:\n{task}\n\nسياق من المنسق ونتائج زملائك:\n{context or '(لا يوجد)'}"}]
    steps, read = 0, []  # read: pages fetch_url actually returned (HTTP 2xx), kept as sources whatever the model claims

    def sources(claimed) -> list[str]:
        out = []
        for u in read + [str(x) for x in (claimed if isinstance(claimed, list) else [])]:
            if u not in out:
                out.append(u)
        return out[:30]

    for steps in range(1, MAX_STEPS + 1):
        try:
            msg = await llm.chat_json(messages, temperature=0.3, max_tokens=2500)
        except ValueError:
            # The text chat_json already received, its continuations included. Production b6634b2bb202 (t5): a new
            # plain request (smaller limit, no continuation) was handed in cut mid-sentence instead.
            raw = getattr(llm, "last_text", "") or await llm.chat(messages, max_tokens=2500)
            if _looks_like_call(raw):  # a cut-off tool call is not an answer (found on production: it was handed in)
                messages += [{"role": "assistant", "content": raw[:1500]},
                             {"role": "user", "content": "ردك السابق استدعاء أداة غير مكتمل أو غير صالح. أرسل JSON صالحًا وأقصر "
                                                         "(قسّم الحساب الطويل على أكثر من استدعاء)، أو سلّم النتيجة بالشكل final."}]
                continue
            text, closed = _scan_final(raw)
            out = await _complete(llm, messages, text, cut=closed is False or getattr(llm, "last_finish", None) == "length")
            return {"output": out, "confidence": 0.3, "sources": sources([]), "read": list(read), "steps": steps}
        action = msg.get("action")
        if action == "tool" and steps < MAX_STEPS:
            name, args = msg.get("tool", ""), msg.get("input", {})
            searched = True
            await emit("tool_call", {"tool": name, "input": args, "why": msg.get("why", "")})
            via = None
            gate_ok, gate_why = gates.pre_tool(name, args)
            if not gate_ok:  # deterministic pre-tool gate: nothing runs (docs/architecture/VERIFICATION_CHAIN.md)
                rec = receipts.record("gate_refused", name, False, args, gate_why, {"ok": False, "gate": "pre_tool", "reason": gate_why})
                await emit("gate_refused", {"tool": name, "reason": gate_why, "receipt": rec["id"] if rec else None})
                messages += [{"role": "assistant", "content": json.dumps(msg, ensure_ascii=False)},
                             {"role": "user", "content": f"رفضت بوابة ما قبل الأداة استدعاء {name}: {gate_why}. لم يُنفَّذ شيء؛ "
                                                         "صحّح المدخل أو أكمل دونه، ولا تدّعِ أنه نُفّذ.\n\nتابع وفق البروتوكول."}]
                continue
            if tool is not None:  # the run's research manager: same reader, one opening per URL, ledger events
                result, via = await tool(name, args, allowed)
            else:
                result = await call_tool(name, args, allowed)
            meta = search_meta(result) if name in ("web_search", "research_sources") else {}
            if name == "research_sources":
                meta["read"] = []  # index listings: discovered, not read (what the manager opened is added below)
            if name == "fetch_url":
                page = fetch_meta(result, (args.get("url") if isinstance(args, dict) else args) or "")
                meta = {"page": page}
                if not page["failure"]:
                    meta["read"] = [page["url"]]
            elif name == "world_bank" and result.startswith(READ_MARK):
                meta = {"read": [result[len(READ_MARK):].split("]", 1)[0]]}
            if via is not None and name != "fetch_url":
                meta["read"] = list(via)  # only what the manager really opened and extracted
            facts = gates.post_tool(name, args, result)
            if meta.get("read") is not None:
                facts["urls"] = list(meta.get("read") or [])
            rec = receipts.record("tool", name, facts["ok"], args, result, facts)
            if rec:
                meta["receipt"] = rec["id"]
            await emit("tool_result", {"tool": name, "preview": result[:400], **meta})
            for u in meta.get("read") or []:
                if u not in read:
                    read.append(u)
            messages += [{"role": "assistant", "content": json.dumps(msg, ensure_ascii=False)},
                         {"role": "user", "content": f"نتيجة الأداة {name}:\n{result}\n\nتابع وفق البروتوكول."}]
            continue
        if action == "final" or "output" in msg:
            out = str(msg.get("output", ""))
            if can_search and not searched and not nudged and steps < MAX_STEPS - 1 and _GAP_ADMITTED.search(out):
                # Production a99c63c14d19: the prices researcher handed in «غير متاح» twice without one search,
                # though the reviewer asked it to search Saudi stores. One push, never more.
                nudged = True
                await emit("search_first", {"steps": steps})
                messages += [{"role": "assistant", "content": json.dumps(msg, ensure_ascii=False)[:1500]},
                             {"role": "user", "content": SEARCH_FIRST}]
                continue
            return {"output": out, "confidence": float(msg.get("confidence") or 0.5),
                    "sources": sources(msg.get("sources")), "read": list(read), "steps": steps,
                    **({"model": msg["model"]} if msg.get("model") else {})}
        messages += [{"role": "assistant", "content": json.dumps(msg, ensure_ascii=False)},
                     {"role": "user", "content": "استدعِ أداة أو سلّم النتيجة النهائية بالشكل المحدد."}]
    messages.append({"role": "user", "content": "نفدت الخطوات. سلّم الآن أفضل نتيجة لديك بالشكل final."})
    try:
        msg = await llm.chat_json(messages)
        return {"output": str(msg.get("output", "")), "confidence": float(msg.get("confidence") or 0.4),
                "sources": sources(msg.get("sources")), "read": list(read), "steps": steps,
                **({"model": msg["model"]} if msg.get("model") else {})}
    except ModelPaused:
        raise  # the model is unavailable: the run pauses; this is not the agent's answer
    except (ValueError, LLMError) as e:
        return {"output": f"تعذر الإنجاز: {e}", "confidence": 0.0, "sources": sources([]), "read": list(read), "steps": steps}
