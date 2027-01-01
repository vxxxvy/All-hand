"""AGOS tool registry: every tool an agent can call, its permission tier, and the one gate all calls go through.

Each tool declares: name, description, JSON schema of its input, source (`builtin` or `mcp:<server>`), tier, side-effect
class and the roles that may use it. `call()` (reached through `tools.call_tool`) enforces the tier:

- auto      runs directly.
- approval  files an AGOS Request (`approvals.py`, kind `tool.call`) with the exact arguments and returns «pending
            owner approval». When the owner approves, those stored arguments run once (`execute_approved`).
- forbidden always refused, and the refusal is written to the tool audit log.

The owner can override a tool's tier (and, for MCP tools, its side-effect class and roles). Overrides live in a file
next to the vault (`tool_policy.json`), not in the database. Tightening is always allowed; a tool whose side-effect
class is `money` or `message` can never be made `auto` (checked when the override is set *and* again on every call,
so a hand-edited file cannot loosen it either). MCP tools default to `approval`; a name that is not registered is
refused, so an unknown tool is never auto. MCP tools are always named `mcp:<server>.<tool>`, so they cannot shadow a
builtin.

`request_email` keeps its own approval flow: its execution *is* filing a mail request (it never sends), so the registry
runs it directly under tier `approval` (`native_approval`).
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace

TIERS = ("auto", "approval", "forbidden")
TIER_RANK = {"auto": 0, "approval": 1, "forbidden": 2}
TIER_AR = {"auto": "تلقائي", "approval": "بموافقة المالك", "forbidden": "محظور"}
SIDE_EFFECTS = ("read", "compute", "write_external", "money", "message")
SIDE_AR = {"read": "قراءة", "compute": "حساب", "write_external": "كتابة خارجية", "money": "مال", "message": "مراسلة"}
from . import jellykit  # noqa: E402  (pure-compute tools, object input)
NEVER_AUTO = ("money", "message")
MCP_PREFIX = "mcp:"
GEN_PREFIX = "gen:"
DISCOVERED_SOURCES = ("local", "oss", "pip")
DISCOVERED_PREFIXES = ("local:", "oss:", "pip:")
# Risk level shown with every tool (derived, never lower than the side effect implies)
RISK = {"read": "low", "compute": "low", "write_external": "high", "money": "critical", "message": "high"}
RISK_OVERRIDE = {"run_shell": "medium", "run_python": "medium", "read_with_session": "high",
                 "registration_verify_read": "high", "owner_browser_input": "high", "owner_browser_fill": "high",
                 "owner_mailbox_read": "high", "credential_probe_read": "high", "owner_browser_login": "medium",
                 "browser_handoff": "medium", "account_register": "high", "toolsmith": "medium"}
_LOCK = threading.RLock()  # re-entrant: overrides() may audit while a writer holds it
_AUDIT_MEM: list[dict] = []
AUDIT_KEEP = 1000


class ToolPolicyError(Exception):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict
    source: str  # "builtin" | "mcp:<server>"
    tier: str  # default tier
    side_effect: str
    roles: frozenset = field(default_factory=frozenset)
    arg: str = ""  # builtins: the single argument name of tools.TOOLS
    native_approval: bool = False
    server: str = ""  # mcp
    remote_name: str = ""  # mcp: the tool's name on its server
    side_floor: str = ""  # mcp: a class the owner cannot reclassify away from (money/message by name)
    endpoint: str = ""  # mcp: "sha256:<hex>" of the server's identity (transport, URL / command, env); 573-H2

    @property
    def is_mcp(self) -> bool:
        return self.source.startswith(MCP_PREFIX)

    @property
    def is_generated(self) -> bool:
        return self.source == "generated"

    @property
    def is_discovered(self) -> bool:
        """Found on the owner's disk by app/tool_loader.py: local:<name>, oss:<project>.<tool>, pip:<dist>.<tool>."""
        return self.source in DISCOVERED_SOURCES

    @property
    def is_external(self) -> bool:
        """Not a builtin: an MCP tool, a promoted generated tool (app/toolsmith.py) or a discovered tool
        (app/tool_loader.py). Approval unless an explicit decision sets auto (the owner's, or discovery's default
        tier for read/compute, bound to the spec); roles come from the spec, not from agents.ROLES."""
        return self.is_mcp or self.is_generated or self.is_discovered


# ------------------------------------------------------------------ builtins
# (side effect, default tier) of each tool in tools.TOOLS. Keep in step with tools.TOOLS: a test checks both match.
BUILTIN_POLICY = {
    # asks the owner himself on his own channel: no third party is messaged, nothing is spent
    "ask_owner": ("read", "auto"),
    "web_search": ("read", "auto"),
    "world_bank": ("read", "auto"),
    "research_sources": ("read", "auto"),
    "fetch_url": ("read", "auto"),
    "calculate": ("compute", "auto"),
    "run_python": ("compute", "auto"),
    "run_shell": ("compute", "auto"),  # the run's sandbox workspace: no network, no secrets
    "write_file": ("compute", "auto"),  # the run's sandbox workspace only
    "read_file": ("read", "auto"),
    "request_email": ("message", "approval"),  # files a mail request; never sends (native approval)
    # files a browser.session_read request; reads nothing before the owner approves (native approval)
    "read_with_session": ("read", "approval"),
    # opens an isolated browser session and asks the owner to complete a login/OTP/MFA/CAPTCHA himself; AGOS never
    # solves any of these. Nothing is submitted on his behalf (app/browser_sessions.py, hand-off)
    "browser_handoff": ("read", "auto"),
    # files an account.register request; nothing is created before the owner approves (native approval)
    "account_register": ("write_external", "approval"),
    # drafts and tests a tool in isolation, then files a tool.promote request (native approval: promotion is the
    # owner's decision, app/toolsmith.py)
    "toolsmith": ("compute", "approval"),
    "add": ("compute", "auto"),
    "add_days": ("compute", "auto"),
    "area_converter": ("compute", "auto"),
    "average_calculator": ("compute", "auto"),
    "bmi_calculator": ("compute", "auto"),
    "break_even_calculator": ("compute", "auto"),
    "bytes_converter": ("compute", "auto"),
    "cagr_calculator": ("compute", "auto"),
    "compound_interest": ("compute", "auto"),
    "date_difference": ("compute", "auto"),
    "dice_roller": ("compute", "auto"),
    "discount_calculator": ("compute", "auto"),
    "divide": ("compute", "auto"),
    "duration_calculator": ("compute", "auto"),
    "electricity_cost_calculator": ("compute", "auto"),
    "exponent_calculator": ("compute", "auto"),
    "factorial_calculator": ("compute", "auto"),
    "fibonacci": ("compute", "auto"),
    "fraction_calculator": ("compute", "auto"),
    "fuel_cost_calculator": ("compute", "auto"),
    "gcd_lcm": ("compute", "auto"),
    "golden_ratio": ("compute", "auto"),
    "length_converter": ("compute", "auto"),
    "logarithm_calculator": ("compute", "auto"),
    "markup_calculator": ("compute", "auto"),
    "modulo_calculator": ("compute", "auto"),
    "multiply": ("compute", "auto"),
    "number_base_converter": ("compute", "auto"),
    "percentage_calculator": ("compute", "auto"),
    "percentage_change": ("compute", "auto"),
    "prime_checker": ("compute", "auto"),
    "profit_margin": ("compute", "auto"),
    "proportion_calculator": ("compute", "auto"),
    "quadratic_solver": ("compute", "auto"),
    "random_name": ("compute", "auto"),
    "random_number": ("compute", "auto"),
    "random_picker": ("compute", "auto"),
    "ratio_calculator": ("compute", "auto"),
    "roi_calculator": ("compute", "auto"),
    "roman_numerals": ("compute", "auto"),
    "rule_of_72": ("compute", "auto"),
    "salary_calculator": ("compute", "auto"),
    "simple_interest": ("compute", "auto"),
    "speed_converter": ("compute", "auto"),
    "split_bill": ("compute", "auto"),
    "subtract": ("compute", "auto"),
    "temperature_converter": ("compute", "auto"),
    "time_calculator": ("compute", "auto"),
    "timestamp_converter": ("compute", "auto"),
    "tip_calculator": ("compute", "auto"),
    "unit_converter": ("compute", "auto"),
    "unit_price": ("compute", "auto"),
    "unix_timestamp": ("compute", "auto"),
    "vat_calculator": ("compute", "auto"),
    "volume_converter": ("compute", "auto"),
    "week_number": ("compute", "auto"),
    "weight_converter": ("compute", "auto"),
    "weighted_average": ("compute", "auto"),
    "working_days": ("compute", "auto"),
    "slugify": ("compute", "auto"),
    "word_count": ("compute", "auto"),
    "reverse_string": ("compute", "auto"),
    "palindrome_check": ("compute", "auto"),
    "anagram_check": ("compute", "auto"),
    "base64_encode": ("compute", "auto"),
    "base64_decode": ("compute", "auto"),
    "hex_encode": ("compute", "auto"),
    "hex_decode": ("compute", "auto"),
    "url_encode": ("compute", "auto"),
    "url_decode": ("compute", "auto"),
    "json_validate": ("compute", "auto"),
    "json_pretty": ("compute", "auto"),
    "csv_to_table": ("compute", "auto"),
    "md5_hash": ("compute", "auto"),
    "sha1_hash": ("compute", "auto"),
    "sha256_hash": ("compute", "auto"),
    "uuid_generate": ("compute", "auto"),
    "luhn_check": ("compute", "auto"),
    "isbn_check": ("compute", "auto"),
    "password_strength": ("compute", "auto"),
    "case_convert": ("compute", "auto"),
    "truncate_text": ("compute", "auto"),
    "extract_urls": ("compute", "auto"),
    "extract_emails": ("compute", "auto"),
    "levenshtein": ("compute", "auto"),
    "rot13": ("compute", "auto"),
    "caesar_cipher": ("compute", "auto"),
    "morse_encode": ("compute", "auto"),
    "morse_decode": ("compute", "auto"),
    "binary_encode": ("compute", "auto"),
    "binary_decode": ("compute", "auto"),
    'amount_in_words': ("compute", "auto"),
    'ascii_converter': ("compute", "auto"),
    'aspect_ratio_calculator': ("compute", "auto"),
    'character_counter': ("compute", "auto"),
    'cidr_splitter': ("compute", "auto"),
    'code_point_converter': ("compute", "auto"),
    'commission_calculator': ("compute", "auto"),
    'conventional_commit': ("compute", "auto"),
    'conversion_rate_calculator': ("compute", "auto"),
    'cpc_calculator': ("compute", "auto"),
    'cpm_calculator': ("compute", "auto"),
    'csv_delimiter_converter': ("compute", "auto"),
    'csv_formatter': ("compute", "auto"),
    'csv_split_column': ("compute", "auto"),
    'csv_to_json': ("compute", "auto"),
    'csv_to_tsv': ("compute", "auto"),
    'ctr_calculator': ("compute", "auto"),
    'dpi_calculator': ("compute", "auto"),
    'duplicate_word_finder': ("compute", "auto"),
    'emi_calculator': ("compute", "auto"),
    'extract_hashtags': ("compute", "auto"),
    'extract_mentions': ("compute", "auto"),
    'extract_numbers': ("compute", "auto"),
    'extract_phone_numbers': ("compute", "auto"),
    'fancy_text_generator': ("compute", "auto"),
    'fancy_to_plain_text': ("compute", "auto"),
    'find_replace': ("compute", "auto"),
    'freelance_rate_calculator': ("compute", "auto"),
    'git_branch_name': ("compute", "auto"),
    'github_url_parser': ("compute", "auto"),
    'grid_calculator': ("compute", "auto"),
    'hashtag_formatter': ("compute", "auto"),
    'html_decode': ("compute", "auto"),
    'html_entities': ("compute", "auto"),
    'http_headers_reference': ("compute", "auto"),
    'http_status': ("compute", "auto"),
    'inflation_calculator': ("compute", "auto"),
    'ip_range_to_cidr': ("compute", "auto"),
    'json_diff': ("compute", "auto"),
    'json_escape': ("compute", "auto"),
    'json_flatten': ("compute", "auto"),
    'json_formatter': ("compute", "auto"),
    'json_minifier': ("compute", "auto"),
    'json_path': ("compute", "auto"),
    'json_sort_keys': ("compute", "auto"),
    'json_to_csv': ("compute", "auto"),
    'json_to_tsv': ("compute", "auto"),
    'json_to_yaml': ("compute", "auto"),
    'json_unescape': ("compute", "auto"),
    'json_unflatten': ("compute", "auto"),
    'json_validator': ("compute", "auto"),
    'jwt_decoder': ("compute", "auto"),
    'jwt_generator': ("compute", "auto"),
    'jwt_inspect': ("compute", "auto"),
    'line_counter': ("compute", "auto"),
    'line_numbers': ("compute", "auto"),
    'loan_calculator': ("compute", "auto"),
    'lorem_ipsum': ("compute", "auto"),
    'markdown_toc': ("compute", "auto"),
    'mime_lookup': ("compute", "auto"),
    'mortgage_calculator': ("compute", "auto"),
    'number_to_words': ("compute", "auto"),
    'paragraph_counter': ("compute", "auto"),
    'percentile_calculator': ("compute", "auto"),
    'px_to_rem': ("compute", "auto"),
    'query_string_builder': ("compute", "auto"),
    'query_string_parser': ("compute", "auto"),
    'reading_time': ("compute", "auto"),
    'regex_escape': ("compute", "auto"),
    'remove_duplicate_lines': ("compute", "auto"),
    'remove_empty_lines': ("compute", "auto"),
    'remove_extra_spaces': ("compute", "auto"),
    'repeated_phrase_finder': ("compute", "auto"),
    'responsive_font_calculator': ("compute", "auto"),
    'revenue_calculator': ("compute", "auto"),
    'reverse_lines': ("compute", "auto"),
    'roas_calculator': ("compute", "auto"),
    'savings_goal': ("compute", "auto"),
    'semver_compare': ("compute", "auto"),
    'sentence_counter': ("compute", "auto"),
    'shuffle_lines': ("compute", "auto"),
    'small_caps_text': ("compute", "auto"),
    'smart_quotes': ("compute", "auto"),
    'sort_lines': ("compute", "auto"),
    'spacing_calculator': ("compute", "auto"),
    'sql_formatter': ("compute", "auto"),
    'sql_in_clause': ("compute", "auto"),
    'sql_insert_generator': ("compute", "auto"),
    'sql_minifier': ("compute", "auto"),
    'standard_deviation': ("compute", "auto"),
    'statistics_calculator': ("compute", "auto"),
    'strip_html_tags': ("compute", "auto"),
    'text_analyzer': ("compute", "auto"),
    'text_cleaner': ("compute", "auto"),
    'text_diff': ("compute", "auto"),
    'text_redactor': ("compute", "auto"),
    'trim_whitespace': ("compute", "auto"),
    'tsv_to_csv': ("compute", "auto"),
    'unicode_inspector': ("compute", "auto"),
    'upside_down_text': ("compute", "auto"),
    'url_cleaner': ("compute", "auto"),
    'url_decoder': ("compute", "auto"),
    'url_encoder': ("compute", "auto"),
    'url_parser': ("compute", "auto"),
    'utm_builder': ("compute", "auto"),
    'utm_cleaner': ("compute", "auto"),
    'viewport_calculator': ("compute", "auto"),
    'whitespace_visualizer': ("compute", "auto"),
    'yaml_to_json': ("compute", "auto"),
    # the owner's own mail test: a real message (to the owner himself); the owner's authenticated click is the
    # approval (native), no role has it, and the effects ledger makes a retry with the same key a replay
    "owner_mail_self_test": ("message", "approval"),
    # an approved mail.send (AGOS Requests): the owner's approval is the approval (native), no role has it; it runs
    # only through tool_contract.run and the effects ledger under a key derived from the request id (app/admin.py)
    "approved_mail_send": ("message", "approval"),
    # the monitor's alert mail (app/monitor.py → admin.send_monitor_alert): always to the connected account itself,
    # the owner's standing decision when he connected it (native), no role has it; runs only through
    # tool_contract.run and the effects ledger under a key derived from the alert id
    "monitor_alert_mail": ("message", "approval"),
    # the approved AGOS Requests other than mail.send / tool.call (app/admin.py _gateway_run): the owner's approval is
    # the approval (native), no role has them; each runs only through tool_contract.run and the effects ledger under
    # a key derived from the request id, and its executor refuses outside this builtin (approvals.require_gateway)
    "approved_session_read": ("read", "approval"),
    "approved_account_register": ("write_external", "approval"),
    "approved_tool_promote": ("write_external", "approval"),
    "approved_whatsapp_send": ("message", "approval"),
    # the read-only verification of an owner-reported registration (app/accounts.py verify_registration →
    # app/admin.py run_registration_verify): one render of the service's identity endpoint with the registration's
    # captured session. The owner's click / standing sweep is the approval (native), no role has it; it runs only
    # through tool_contract.run, and browser_sessions.use refuses outside it (and approved_session_read)
    "registration_verify_read": ("read", "approval"),
    # F3: the owner's own input into a live login / hand-off context (app/admin.py run_owner_effect, called by the
    # owner's authenticated endpoints in app/browser_sessions.py and app/accounts.py): it types into a third-party
    # page, so write_external; the typed values never enter the registry, the contract or a receipt
    "owner_browser_input": ("write_external", "approval"),
    "owner_browser_fill": ("write_external", "approval"),
    # F3: every Telegram Bot API call (app/telegram.py through app/admin.py run_owner_effect). Owner-only recipients
    # are the contract policy (tool_contract.POLICIES -> telegram.send_policy / chat_policy / bot_admin_policy)
    "telegram_owner_send": ("message", "approval"),
    "telegram_owner_chat": ("message", "approval"),
    "telegram_bot_admin": ("write_external", "approval"),
    # F3 (#579 review B1/B2/H1/H2): every Google OAuth / Gmail read, credential probe and MCP server contact made for
    # the owner's own endpoints (app/admin.py run_owner_effect). Each choke point refuses outside its builtin:
    # admin._http (Google), mail_otp._imap_connect (IMAP), accounts._probe, mcp_client._run_ops.
    "google_account_admin": ("write_external", "approval"),
    "owner_mailbox_read": ("read", "approval"),
    "credential_probe_read": ("read", "approval"),
    "mcp_server_admin": ("write_external", "approval"),
    "owner_browser_login": ("read", "approval"),
}
# Declared external effects that do NOT yet go through the effects ledger. Listed in the tools page/manifest and every
# use is audited (event unledgered_send); admin.gmail_send refuses any send that is neither in a ledger slot nor here.
UNLEDGERED_EFFECTS: dict[str, dict] = {}  # empty since roadmap 1.7: monitor alerts run through the ledger
APPROVED_REQUEST_TOOLS = ("approved_session_read", "approved_account_register", "approved_tool_promote",
                          "approved_whatsapp_send")
# Owner-internal gateway reads that are not AGOS Requests (app/admin.py run_registration_verify)
OWNER_READ_TOOLS = ("registration_verify_read",)
# The owner's own browser input and the owner's Telegram channel (F3): run only by app/admin.py run_owner_effect
OWNER_INPUT_TOOLS = ("owner_browser_input", "owner_browser_fill")
OWNER_CHANNEL_TOOLS = ("telegram_owner_send", "telegram_owner_chat", "telegram_bot_admin")
# The owner's own service calls (F3, #579): Google account connect / disconnect, mailbox reads, credential probes,
# MCP server contact. Run only by app/admin.py run_owner_effect
OWNER_SERVICE_TOOLS = ("google_account_admin", "owner_mailbox_read", "credential_probe_read", "mcp_server_admin",
                       "owner_browser_login")
OWNER_EFFECT_TOOLS = (*OWNER_INPUT_TOOLS, *OWNER_CHANNEL_TOOLS, *OWNER_SERVICE_TOOLS)
NATIVE_APPROVAL = ("request_email", "read_with_session", "account_register", "toolsmith", "owner_mail_self_test",
                   "approved_mail_send", "monitor_alert_mail", *APPROVED_REQUEST_TOOLS, *OWNER_READ_TOOLS,
                   *OWNER_EFFECT_TOOLS)
_OBJECT_ARGS = ("write_file", "request_email", "ask_owner", "browser_handoff", "account_register", "toolsmith",
                "owner_mail_self_test", "approved_mail_send", "monitor_alert_mail", *APPROVED_REQUEST_TOOLS,
                *OWNER_READ_TOOLS, *OWNER_EFFECT_TOOLS,
    "add", "add_days", "area_converter", "average_calculator", "bmi_calculator", "break_even_calculator", "bytes_converter", "cagr_calculator", "compound_interest", "date_difference", "dice_roller", "discount_calculator", "divide", "duration_calculator", "electricity_cost_calculator", "exponent_calculator", "factorial_calculator", "fibonacci", "fraction_calculator", "fuel_cost_calculator", "gcd_lcm", "golden_ratio", "length_converter", "logarithm_calculator", "markup_calculator", "modulo_calculator", "multiply", "number_base_converter", "percentage_calculator", "percentage_change", "prime_checker", "profit_margin", "proportion_calculator", "quadratic_solver", "random_name", "random_number", "random_picker", "ratio_calculator", "roi_calculator", "roman_numerals", "rule_of_72", "salary_calculator", "simple_interest", "speed_converter", "split_bill", "subtract", "temperature_converter", "time_calculator", "timestamp_converter", "tip_calculator", "unit_converter", "unit_price", "unix_timestamp", "vat_calculator", "volume_converter", "week_number", "weight_converter", "weighted_average", "working_days",
    "slugify", "word_count", "reverse_string", "palindrome_check", "anagram_check", "base64_encode", "base64_decode", "hex_encode", "hex_decode", "url_encode", "url_decode", "json_validate", "json_pretty", "csv_to_table", "md5_hash", "sha1_hash", "sha256_hash", "uuid_generate", "luhn_check", "isbn_check", "password_strength", "case_convert", "truncate_text", "extract_urls", "extract_emails", "levenshtein", "rot13", "caesar_cipher", "morse_encode", "morse_decode", "binary_encode", "binary_decode",
    'amount_in_words',
    'ascii_converter',
    'aspect_ratio_calculator',
    'character_counter',
    'cidr_splitter',
    'code_point_converter',
    'commission_calculator',
    'conventional_commit',
    'conversion_rate_calculator',
    'cpc_calculator',
    'cpm_calculator',
    'csv_delimiter_converter',
    'csv_formatter',
    'csv_split_column',
    'csv_to_json',
    'csv_to_tsv',
    'ctr_calculator',
    'dpi_calculator',
    'duplicate_word_finder',
    'emi_calculator',
    'extract_hashtags',
    'extract_mentions',
    'extract_numbers',
    'extract_phone_numbers',
    'fancy_text_generator',
    'fancy_to_plain_text',
    'find_replace',
    'freelance_rate_calculator',
    'git_branch_name',
    'github_url_parser',
    'grid_calculator',
    'hashtag_formatter',
    'html_decode',
    'html_entities',
    'http_headers_reference',
    'http_status',
    'inflation_calculator',
    'ip_range_to_cidr',
    'json_diff',
    'json_escape',
    'json_flatten',
    'json_formatter',
    'json_minifier',
    'json_path',
    'json_sort_keys',
    'json_to_csv',
    'json_to_tsv',
    'json_to_yaml',
    'json_unescape',
    'json_unflatten',
    'json_validator',
    'jwt_decoder',
    'jwt_generator',
    'jwt_inspect',
    'line_counter',
    'line_numbers',
    'loan_calculator',
    'lorem_ipsum',
    'markdown_toc',
    'mime_lookup',
    'mortgage_calculator',
    'number_to_words',
    'paragraph_counter',
    'percentile_calculator',
    'px_to_rem',
    'query_string_builder',
    'query_string_parser',
    'reading_time',
    'regex_escape',
    'remove_duplicate_lines',
    'remove_empty_lines',
    'remove_extra_spaces',
    'repeated_phrase_finder',
    'responsive_font_calculator',
    'revenue_calculator',
    'reverse_lines',
    'roas_calculator',
    'savings_goal',
    'semver_compare',
    'sentence_counter',
    'shuffle_lines',
    'small_caps_text',
    'smart_quotes',
    'sort_lines',
    'spacing_calculator',
    'sql_formatter',
    'sql_in_clause',
    'sql_insert_generator',
    'sql_minifier',
    'standard_deviation',
    'statistics_calculator',
    'strip_html_tags',
    'text_analyzer',
    'text_cleaner',
    'text_diff',
    'text_redactor',
    'trim_whitespace',
    'tsv_to_csv',
    'unicode_inspector',
    'upside_down_text',
    'url_cleaner',
    'url_decoder',
    'url_encoder',
    'url_parser',
    'utm_builder',
    'utm_cleaner',
    'viewport_calculator',
    'whitespace_visualizer',
    'yaml_to_json',
)

def _builtin_schema(name: str, arg: str) -> dict:
    t = {"type": "object"} if name in _OBJECT_ARGS else {"type": "string"}
    return {"type": "object", "properties": {arg: t}, "required": [arg]}


def builtins() -> dict[str, ToolSpec]:
    from . import tools
    from .agents import ROLES
    out = {}
    for name, t in tools.TOOLS.items():
        side, tier = BUILTIN_POLICY.get(name, ("write_external", "approval"))  # a new builtin without policy: not auto
        roles = frozenset(r.id for r in ROLES.values() if name in r.tools)
        out[name] = ToolSpec(name, t["desc"], _builtin_schema(name, t["arg"]), "builtin", tier, side, roles,
                             arg=t["arg"], native_approval=(name in NATIVE_APPROVAL))
    return out


# ------------------------------------------------------------------ storage (files next to the vault)
def _dir() -> str:
    return os.environ.get("AGOS_TOOLS_DIR") or os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json"))


def policy_path() -> str:
    return os.path.join(_dir(), "tool_policy.json")


def audit_path() -> str:
    return os.path.join(_dir(), "tool_audit.json")


def writable() -> bool:
    d = _dir()
    return os.path.isdir(d) and os.access(d, os.W_OK)


def read_json(p: str, default: dict) -> dict:
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else dict(default)
    except FileNotFoundError:
        return dict(default)
    except (OSError, ValueError):
        return dict(default)


def write_json(p: str, d: dict) -> None:
    os.makedirs(os.path.dirname(p) or ".", mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p) or ".", prefix=".tools.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ------------------------------------------------------------------ the signed policy (audit C-6)
# tool_policy.json is next to the vault, so anything running as the app's uid can rewrite it. Every write by the
# owner's API carries an HMAC (key_authority.integrity, HKDF info POLICY_INFO; outside it: a per-process key) over the
# canonical overrides. A file whose MAC does not verify (hand-edited, rewritten by agent code, deleted) is not
# trusted to grant anything: its entries lose their spec_sha, so every loosening is "unbound" and fails closed to
# needs-approval (binding()), while its tightenings still apply. And while the process runs, the last verified
# policy is kept in memory: removing an owner's "forbidden" from the file (or the file itself) does not lift it.
POLICY_INFO = b"agos-tool-policy-v1"
_PROC_KEY = os.urandom(32)  # last resort only: no KEK, outside production, and no writable directory for a key file
_SIGNED: dict = {}  # policy path -> last verified overrides
_SEAL_FAILED: set = set()  # policy paths whose last vault seal failed
_VERIFIED: dict = {}  # policy path -> (stat signature, mac) already checked
POLICY_KEY_FILE = ".tool_policy.key"
SEAL_NAME = "TOOL_POLICY_SEAL"
_SEAL_CHECKED: set = set()


class PolicyKeyMissing(ToolPolicyError):
    pass


def policy_key_path() -> str:
    """Where the development key lives. Report 7, H-4: it sat next to tool_policy.json, so whoever could write the
    policy could read the key and sign anything. It is now kept outside the tools folder: AGOS_TOOL_POLICY_KEY_FILE,
    else ~/.config/agos/ (one key per tools folder). Same-uid code can still reach it: that is why a policy signed with
    this key never loosens a tool while same-uid execution is on (local_key_may_grant) and why production needs a KEK."""
    explicit = os.environ.get("AGOS_TOOL_POLICY_KEY_FILE", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    tag = hashlib.sha256(os.path.realpath(os.path.dirname(policy_path()) or ".").encode()).hexdigest()[:16]
    return os.path.join(base, "agos", f"tool_policy.{tag}.key")


def _read_key(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            k = f.read()
        return k[:64] if len(k) >= 32 else None
    except OSError:
        return None


def _policy_key_file() -> bytes | None:
    """Audit 2026-12-27 M-3: the fallback key was random per process, so after a restart no MAC verified. Outside
    production without a KEK the key is kept in a 0600 file created once, outside the tools folder (report 7, H-4).
    A key left next to the policy by an older version is moved out, then deleted."""
    path = policy_key_path()
    k = _read_key(path)
    if k:
        return k
    old = os.path.join(os.path.dirname(policy_path()) or ".", POLICY_KEY_FILE)
    legacy = _read_key(old)
    try:
        os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        k = legacy or os.urandom(32)
        with os.fdopen(fd, "wb") as f:
            f.write(k)
    except FileExistsError:
        k = _read_key(path)
    except OSError:
        return None
    if legacy and os.path.exists(old):
        try:
            os.remove(old)
        except OSError:
            pass
    return k


def local_key_may_grant() -> bool:
    """A signed policy may loosen a tool only when no untrusted code runs as the app's uid. With AGOS_LOCAL_EXEC=1
    (code runs as this uid and can read any key the app holds: the local key, dev_kek, a KEK in the environment) only
    tightenings are honoured, whichever key signed (report 7, H-4 with M-1; re-audit 2, N-7)."""
    from . import tools  # noqa: PLC0415
    try:
        return not tools.local_exec_enabled()
    except Exception:  # noqa: BLE001
        return False


def _policy_signer():
    from . import key_authority
    try:
        return key_authority.integrity(POLICY_INFO)
    except Exception:  # noqa: BLE001  (no KEK / authority)
        import hmac as _hmac

        from .bootstrap import production  # noqa: PLC0415
        if production():
            class _Closed:  # production without a key: nothing verifies, nothing can be signed (fail closed)
                def mac(self, msg: bytes) -> str:
                    raise PolicyKeyMissing("tool policy key missing in production (AGOS_BYOK_KEK or the key authority)")

                def verify(self, msg: bytes, tag: str) -> bool:
                    return False
            return _Closed()
        key = _policy_key_file() or _PROC_KEY

        class _Local:
            local = True

            def mac(self, msg: bytes) -> str:
                return _hmac.new(key, msg, hashlib.sha256).hexdigest()

            def verify(self, msg: bytes, tag: str) -> bool:
                return _hmac.compare_digest(str(tag or ""), self.mac(msg))
        return _Local()


def _seal_put(ov: dict) -> None:
    """A copy of the last owner-signed policy in the encrypted vault: after a restart, a tampered or deleted
    tool_policy.json still cannot lift a tightening the owner made (the vault, unlike the policy file, is
    authenticated with the KEK)."""
    try:
        from . import vault  # noqa: PLC0415
        vault.put(SEAL_NAME, json.dumps(ov or {"_": "empty"}, sort_keys=True, ensure_ascii=False, default=str), "tool_policy",
                  readers=["server:tool_policy"])
    except Exception as e:  # noqa: BLE001  no vault key: the file MAC alone
        # report 7 re-audit 2, N-7: this failed silently, so with no vault a restart lost the owner's tightenings
        # under AGOS_LOCAL_EXEC=1. It is said, in the audit log and in policy_seal_ok().
        _SEAL_FAILED.add(policy_path())
        try:
            audit("policy_seal_failed", "", "system", f"the vault copy of the tool policy was not written "
                  f"({type(e).__name__}): after a restart only the policy file's tightenings are certain", run_id="")
        except Exception:  # noqa: BLE001
            pass
        return
    _SEAL_FAILED.discard(policy_path())


def policy_seal_ok() -> bool:
    """Was the last owner policy also sealed in the vault (needed for tightenings to survive a restart when local
    execution can rewrite the policy file)?"""
    return policy_path() not in _SEAL_FAILED


def _seal_get() -> dict | None:
    try:
        from . import vault  # noqa: PLC0415
        raw = vault.read(SEAL_NAME, "server:tool_policy", "policy seal")
        d = json.loads(raw) if raw else None
        if isinstance(d, dict):
            d.pop("_", None)
            return d
        return None
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ policy loss (audit 22, H-2)
# The policy file, the vault (with its seal) and the audit are all in dirname(AGOS_VAULT_PATH), which the app's uid
# writes: deleting that folder used to look exactly like a fresh install, and an owner's «forbidden» was lifted. Now
# every owner write also records a signed policy_epoch in the vault and a signed seal of the policy OUTSIDE that
# folder (AGOS_POLICY_STATE_DIR, else ~/.config/agos). With no policy file and no vault seal, the state is:
#   lost          a seal outside, an epoch in the vault, or an owner trace in the audit exists: the outside seal's
#                 decisions apply (when its MAC verifies) and every tool that is neither read nor compute is forbidden
#                 (compute too when the seal does not verify); a policy_lost event is written;
#   uninitialised production, nothing at all: the same floor, until the owner declares a fresh install with
#                 `agos policy init` (a fresh install is not inferred from missing files in production);
#   fresh         outside production, nothing at all (or AGOS_POLICY_REQUIRE_INIT=1 makes it uninitialised).
# Limit, said plainly: code running as the app's uid can also delete the outside seal (same uid); production then
# falls to «uninitialised» (fail closed), development to «fresh». A seal no uid of the app can write needs a
# separate signer (D-0088, OT-2): not this change.
EPOCH_NAME = "TOOL_POLICY_EPOCH"
SEAL_FILE_INFO = b"agos-tool-policy-seal-v1\n"
OWNER_TRACE_EVENTS = ("override_set", "override_reset", "policy_init")
_LOST: dict = {}  # policy path -> the owner's decisions to write on top of, while the floor is in force
_ABSENT: dict = {}  # policy path -> (stat key, state, overrides) of the last absent-policy decision


def _production() -> bool:
    from .bootstrap import production  # noqa: PLC0415
    try:
        return bool(production())
    except Exception:  # noqa: BLE001  cannot tell: the strict reading
        return True


def _strict() -> bool:
    """Production, or AGOS_POLICY_REQUIRE_INIT=1: a fresh install is declared, never inferred, and the state
    directory outside the vault folder is required (directive 5, §1.2)."""
    return _production() or os.environ.get("AGOS_POLICY_REQUIRE_INIT", "").strip() == "1"


def policy_state_dir() -> str:
    """AGOS_POLICY_STATE_DIR. Outside strict mode only, ~/.config/agos when unset. In strict mode there is no
    fallback: the production image has HOME=/nonexistent (Dockerfile:39), so the fallback was never writable and the
    seal was silently never written (directive 5, §1.2 b). "" when unusable in strict mode (policy_state_dir_problem)."""
    explicit = os.environ.get("AGOS_POLICY_STATE_DIR", "").strip()
    if not explicit and not _strict():
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        explicit = os.path.join(base, "agos")
    if _strict() and policy_state_dir_problem(explicit):
        return ""
    return explicit


def policy_state_dir_problem(d: str | None = None) -> str:
    """Why the state directory cannot hold the outside seal ("" when it can). Strict mode: unset, inside
    dirname(AGOS_VAULT_PATH) (deleting the vault folder would take the seal with it), or not writable (created when
    missing, then a probe file is written and removed). /ready answers 503 while this is not "" in production."""
    if d is None:
        d = os.environ.get("AGOS_POLICY_STATE_DIR", "").strip()
        if not d and not _strict():
            return ""
    if not d:
        return "AGOS_POLICY_STATE_DIR is not set"
    real = os.path.realpath(d)
    vault_dir = os.path.dirname(os.environ.get("AGOS_VAULT_PATH", "/data/vault/vault.json"))  # its folder only
    for folder in {os.path.realpath(vault_dir or "."), os.path.realpath(_dir() or ".")}:
        if real == folder or real.startswith(folder + os.sep):  # the vault folder, or the policy's own folder
            return "AGOS_POLICY_STATE_DIR is inside the vault folder"
    try:
        os.makedirs(real, mode=0o700, exist_ok=True)
        probe = os.path.join(real, f".probe.{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
    except OSError as e:
        return f"AGOS_POLICY_STATE_DIR is not writable ({type(e).__name__})"
    return ""


def policy_seal_path() -> str:
    """The outside seal of the policy of this tools folder (one per folder, like the development key); "" when the
    state directory is unusable in strict mode (nothing is written next to the working directory)."""
    d = policy_state_dir()
    if not d:
        return ""
    tag = hashlib.sha256(os.path.realpath(os.path.dirname(policy_path()) or ".").encode()).hexdigest()[:16]
    return os.path.join(d, f"tool_policy.{tag}.seal.json")


def _seal_file_body(ov: dict, epoch: int, init: bool) -> bytes:
    return SEAL_FILE_INFO + json.dumps({"epoch": int(epoch), "init": bool(init), "overrides": ov}, sort_keys=True,
                                       separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _seal_file_get() -> tuple[bool, dict | None, int]:
    """(exists, the owner's overrides when the MAC verifies else None, epoch)."""
    path = policy_seal_path()
    if not path or not os.path.exists(path):
        return False, None, 0
    d = read_json(path, {})
    ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else None
    try:
        epoch = int(d.get("epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    if ov is None:
        return True, None, epoch
    try:
        ok = _policy_signer().verify(_seal_file_body(ov, epoch, bool(d.get("init"))), str(d.get("mac") or ""))
    except Exception:  # noqa: BLE001
        ok = False
    return True, (json.loads(json.dumps(ov)) if ok else None), epoch


def _epoch_get() -> int:
    try:
        from . import vault  # noqa: PLC0415
        raw = vault.read(EPOCH_NAME, "server:tool_policy", "policy epoch")
        return int(json.loads(raw).get("epoch") or 0) if raw else 0
    except Exception:  # noqa: BLE001
        return 0


def _record_epoch(ov: dict, init: bool = False) -> None:
    """The signed epoch in the vault and the signed seal outside the vault folder (every owner write)."""
    epoch = max(_epoch_get(), _seal_file_get()[2]) + 1
    try:
        from . import vault  # noqa: PLC0415
        vault.put(EPOCH_NAME, json.dumps({"epoch": epoch, "at": int(time.time()),
                                          "mac": _policy_signer().mac(_seal_file_body({}, epoch, init))}),
                  "tool_policy", readers=["server:tool_policy"])
    except Exception as e:  # noqa: BLE001
        _note_once(("epoch_failed", policy_path()), "policy_seal_failed",
                   f"the policy epoch was not written in the vault ({type(e).__name__})")
    try:
        d = {"epoch": epoch, "init": bool(init), "at": int(time.time()), "overrides": ov,
             "mac": _policy_signer().mac(_seal_file_body(ov, epoch, init))}
        if not policy_seal_path():
            raise OSError(policy_state_dir_problem())
        write_json(policy_seal_path(), d)
    except Exception as e:  # noqa: BLE001
        _SEAL_FAILED.add(policy_path())
        _note_once(("outside_seal_failed", policy_path()), "policy_seal_failed",
                   f"the policy seal outside the vault folder was not written ({type(e).__name__})")
    _LOST.pop(policy_path(), None)
    _ABSENT.pop(policy_path(), None)


def _note_once(key: tuple, event: str, detail: str) -> None:
    if key in _STALE_SEEN:
        return
    _STALE_SEEN.add(key)
    try:
        audit(event, "", "system", detail, run_id="")
    except Exception:  # noqa: BLE001
        pass


def _owner_trace() -> bool:
    log = read_json(audit_path(), {"audit": []}).get("audit")
    return isinstance(log, list) and any(isinstance(e, dict) and e.get("event") in OWNER_TRACE_EVENTS for e in log)


def _stat(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (st.st_size, st.st_mtime_ns, st.st_ino)
    except OSError:
        return ()


def _floor_tools() -> dict:
    try:
        return _live_tools()
    except Exception:  # noqa: BLE001
        return builtins()


def _absent_policy() -> tuple[str, dict]:
    """No policy file content and no restored owner policy: (state, overrides in force). See the block above."""
    p = policy_path()
    key = (_stat(policy_seal_path()), _stat(audit_path()), _stat(_dir()),  # the folder: the vault file came or went
           _production(), os.environ.get("AGOS_POLICY_REQUIRE_INIT", ""))
    hit = _ABSENT.get(p)
    if hit and hit[0] == key:
        return hit[1], hit[2]
    exists, sealed, _epoch = _seal_file_get()
    if exists or _epoch_get() or _owner_trace():
        state = "lost"
    elif _strict():
        state = "uninitialised"
    else:
        _ABSENT[p] = (key, "fresh", {})
        return "fresh", {}
    base = {k: dict(v) for k, v in (sealed or {}).items() if isinstance(v, dict)}
    out = {k: dict(v) for k, v in base.items()}
    # «uninitialised» (no trace at all) and a seal that does not verify say nothing of the owner's decisions: only
    # read stays. Compute stays only when a verified outside seal carries them (directive 5, §1.2 c: an owner's
    # «forbidden» on a compute tool fell to auto under the compute exemption).
    strict = ("read", "compute") if (state == "lost" and sealed is not None) else ("read",)
    for name, spec in _floor_tools().items():
        if spec.side_effect not in strict:
            out[name] = {**{k: v for k, v in out.get(name, {}).items() if k != "spec_sha"}, "tier": "forbidden",
                         "lost": True}
    _LOST[p] = base
    _note_once((state, p, key[0]), "policy_lost" if state == "lost" else "policy_uninitialised",
               ("the tool policy and its vault seal are gone but an owner policy existed (seal outside the vault "
                f"folder: {'verified' if sealed is not None else 'absent or not verified' }): every tool that is "
                "not read or compute is forbidden until the owner writes the policy again")
               if state == "lost" else
               "production without a declared install (agos policy init --force): every tool that is not read is "
               "forbidden")
    _ABSENT[p] = (key, state, out)
    return state, {k: dict(v) for k, v in out.items()}


def policy_state() -> dict:
    """{state: initialised|signed|unsigned|lost|uninitialised|fresh, seal_verified, epoch} for the owner's view."""
    d = read_json(policy_path(), {"overrides": {}})
    ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
    mac = str(d.get("mac") or "")
    exists, sealed, epoch = _seal_file_get()
    if ov or mac:
        state = ("initialised" if not ov else "signed") if _verify_policy(policy_path(), ov, mac) else "unsigned"
    else:
        overrides()  # restores the vault seal into _SIGNED on a restart
        state = ("signed" if _SIGNED.get(policy_path()) else "initialised") if policy_path() in _SIGNED \
            else _absent_policy()[0]
    return {"state": state, "seal_exists": exists, "seal_verified": sealed is not None, "epoch": epoch}


def _write_base() -> dict:
    """What an owner write starts from: the policy in force, without the loss floor (the owner's own decisions)."""
    ov = overrides()
    p = policy_path()
    if p in _LOST:
        return {k: dict(v) for k, v in _LOST[p].items()}
    return {k: dict(v) for k, v in ov.items() if not (isinstance(v, dict) and v.get("lost"))}


def policy_init(actor: str = "owner", force: bool = False) -> tuple[bool, str]:
    """`agos policy init`: the owner declares a fresh install (an empty, signed policy and its seals). Refused over
    an existing policy, seal or owner trace unless force (then audited as policy_init_forced)."""
    st = policy_state()
    # directive 5, §1.2 c: in strict mode «uninitialised» is what a deleted folder looks like when the outside seal
    # is gone too, so it needs --force like any other state but «fresh» (outside strict mode, nothing at all)
    if st["state"] != "fresh" and not force:
        return False, f"refused: the tool policy is {st['state']} (use --force to declare a fresh install anyway)"
    if _strict() and policy_state_dir_problem():
        return False, f"refused: {policy_state_dir_problem()} (the seal outside the vault folder cannot be written)"
    if not writable():
        return False, "refused: the tools folder is not writable"
    with _LOCK:
        _LOST.pop(policy_path(), None)
        write_policy({"overrides": {}}, init=True)
    audit("policy_init_forced" if st["state"] != "fresh" else "policy_init", "",
          actor, f"fresh install declared (was {st['state']})", run_id="")
    return True, "ok: fresh install declared"


def _policy_body(ov: dict) -> bytes:
    return b"agos-tool-policy-v1\n" + json.dumps(ov, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                                 default=str).encode("utf-8")


def write_policy(d: dict, init: bool = False) -> None:
    """Write tool_policy.json with its MAC (the only way the policy is written), then the vault seal, the vault
    epoch and the outside seal (audit 22, H-2)."""
    ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
    out = {k: v for k, v in d.items() if k != "mac"}
    out["overrides"] = ov
    out["mac"] = _policy_signer().mac(_policy_body(ov))
    write_json(policy_path(), out)
    _SIGNED[policy_path()] = json.loads(json.dumps(ov))
    _seal_put(ov)
    _record_epoch(ov, init)


def policy_signed() -> bool:
    """Does the file on disk carry a valid MAC (an empty or missing file counts as signed: nothing to grant)?"""
    d = read_json(policy_path(), {"overrides": {}})
    ov = d.get("overrides") if isinstance(d.get("overrides"), dict) else {}
    mac = str(d.get("mac") or "")
    if not ov and not mac:
        return not _SIGNED.get(policy_path())  # empty and unsigned: fine on a fresh install, not after a grant
    return _verify_policy(policy_path(), ov, mac)


def _verify_policy(p: str, ov: dict, mac: str) -> bool:
    # report 7, H-2: the cache was keyed on (mtime, size, inode), so a same-size edit with the mtime put back kept the
    # old verdict. It is keyed on a hash of the content that is verified, so any change of a byte re-verifies.
    sig = hashlib.sha256(_policy_body(ov)).hexdigest()
    if _VERIFIED.get(p) == (sig, mac):
        return True
    try:
        ok = bool(mac) and _policy_signer().verify(_policy_body(ov), mac)
    except Exception:  # noqa: BLE001
        ok = False
    if ok:
        _VERIFIED[p] = (sig, mac)
    return ok


def _tightenings_only(ov: dict) -> dict:
    """Of a policy, what can only restrict: forbidden tiers and approval tiers, no roles added, no auto."""
    rank = {"auto": 0, "approval": 1, "forbidden": 2}
    out = {}
    for name, o in ov.items():
        if not isinstance(o, dict) or o.get("tier") not in ("forbidden", "approval"):
            continue
        spec = get(name)
        if o["tier"] == "forbidden" or (spec is not None and rank[o["tier"]] > rank.get(getattr(spec, "tier", "auto"), 0)):
            out[name] = {"tier": o["tier"]}
    return out


def _union_tightenings(a: dict, b: dict) -> dict:
    rank = {"auto": 0, "approval": 1, "forbidden": 2}
    out = {k: dict(v) for k, v in a.items()}
    for k, v in b.items():
        if k not in out:
            out[k] = dict(v)
        elif rank.get(v.get("tier"), 0) > rank.get(out[k].get("tier"), 0):
            out[k] = {**out[k], "tier": v["tier"]}
    return out


def overrides() -> dict:
    p = policy_path()
    d = read_json(p, {"overrides": {}})
    ov = d.get("overrides")
    ov = ov if isinstance(ov, dict) else {}
    mac = str(d.get("mac") or "")
    if mac and _verify_policy(p, ov, mac):
        # report 7 re-audit 2, N-7: this was limited to the local key, but out of production bootstrap installs a
        # dev_kek file and the signer is then the key authority, so a self-signed loosening passed. With
        # AGOS_LOCAL_EXEC=1 every key this process holds is readable by the code it runs (key files, dev_kek, and the
        # environment through /proc): no signature is the owner's alone, whichever key made it.
        if not local_key_may_grant():
            # report 7 re-audit, N-2: code running as this uid can read the development key and sign an EMPTY policy,
            # and «tightenings only» of an empty policy put a forbidden tool back to auto. Removing a tightening is a
            # loosening too: the result is the union of the last owner-written tightenings (this process, else the
            # vault seal) and the file's, the stricter tier winning. Lifting a tightening in development needs
            # AGOS_LOCAL_EXEC off (or a KEK), or the owner API in the running process (write_policy).
            if p not in _SIGNED and p not in _SEAL_CHECKED:
                _SEAL_CHECKED.add(p)
                seal = _seal_get()
                if seal:
                    _SIGNED[p] = seal
            # The owner's truth is what the owner API wrote (this process), else its vault seal: that is honoured in
            # full, grants included; the file, whatever key signed it, can only add tightenings to it.
            base = {k: dict(v) for k, v in (_SIGNED.get(p) or {}).items() if isinstance(v, dict)}
            return _union_tightenings(base, _tightenings_only(ov))
        _SIGNED[p] = ov
        return ov
    if p not in _SIGNED and p not in _SEAL_CHECKED:  # a restart: the vault's copy of the last signed policy
        _SEAL_CHECKED.add(p)
        seal = _seal_get()
        if not seal and (ov or mac):  # a tampered file and no vault seal: the outside seal is the owner's last word
            seal = _seal_file_get()[1]
        if seal:
            _SIGNED[p] = seal
    if not ov and not mac and p not in _SIGNED:
        # audit 22, H-2: this was «return {}» for any missing policy, so deleting the vault folder lifted every
        # owner «forbidden». A fresh install is now only the state with no trace of an owner policy anywhere.
        return _absent_policy()[1]
    # unsigned or tampered: the last verified policy (this process, else the vault seal), plus only the file's tightenings
    out = {k: dict(v) for k, v in (_SIGNED.get(p) or {}).items() if isinstance(v, dict)}
    for name, o in ov.items():
        if not isinstance(o, dict):
            continue
        o = {k: v for k, v in o.items() if k != "spec_sha"}  # not an owner decision about any spec
        if name not in out:
            # report 7, M-4: an unsigned file granted a tool it did not know before. Only a tightening is taken.
            if o.get("tier") == "forbidden":
                out[name] = {"tier": "forbidden"}
        elif o.get("tier") == "forbidden":
            out[name] = {**out[name], "tier": "forbidden"}
    if ov or p in _SIGNED:
        key = ("policy_unsigned", p, str(d.get("mac") or "")[:16], len(ov))
        if key not in _STALE_SEEN:
            _STALE_SEEN.add(key)
            try:
                audit("policy_unsigned", "", "system", "tool_policy.json changed outside the owner API: grants in it "
                      "are not honoured", run_id="")
            except Exception:  # noqa: BLE001
                pass
    return out


def audit(event: str, tool: str = "", actor: str = "", detail: str = "", args=None, run_id: str | None = None) -> dict:
    """Append one entry (never argument values: only their hash)."""
    from . import approvals
    e = {"at": int(time.time()), "event": event, "tool": tool[:200], "actor": actor[:20], "detail": str(detail)[:300],
         "run_id": (approvals.RUN_ID.get() if run_id is None else run_id)[:64]}
    if args is not None:
        try:
            e["args_sha"] = approvals.args_sha(args)[:16]
        except (TypeError, ValueError):
            e["args_sha"] = "unhashable"
    with _LOCK:
        _AUDIT_MEM.append(e)
        del _AUDIT_MEM[:-AUDIT_KEEP]
        if writable():
            try:
                d = read_json(audit_path(), {"audit": []})
                log = d.get("audit") if isinstance(d.get("audit"), list) else []
                log.append(e)
                write_json(audit_path(), {"audit": log[-AUDIT_KEEP:]})
            except OSError:
                pass
    return e


def audit_log(limit: int = 100) -> list[dict]:
    if writable() and os.path.exists(audit_path()):
        log = read_json(audit_path(), {"audit": []}).get("audit") or []
    else:
        log = list(_AUDIT_MEM)
    return list(reversed(log[-limit:]))


# ------------------------------------------------------------------ spec pinning
def spec_sha(spec: ToolSpec) -> str:
    """sha256 of the canonical JSON of what an owner decision is about: the tool's name, schema and description, and
    what it touches and where it runs (source, server, remote name, side effect and its floor, default tier, roles,
    native approval). An MCP refresh or a re-promotion that changes any of them changes this hash: a server that
    re-labels `read` as `write_external`, or maps the same local name to another remote tool, voids the grant."""
    doc = {"name": spec.name, "schema": spec.schema, "description": spec.description, "source": spec.source,
           "server": spec.server, "remote_name": spec.remote_name, "side_effect": spec.side_effect,
           "side_floor": spec.side_floor, "tier": spec.tier, "roles": sorted(str(r) for r in spec.roles),
           "native_approval": bool(spec.native_approval), "arg": spec.arg}
    if spec.endpoint:  # review 573-H2: WHERE an MCP tool runs is part of what was reviewed and granted
        doc["endpoint"] = spec.endpoint
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _grants(spec: ToolSpec, ov: dict) -> bool:
    """Does this override loosen anything? A lower tier than the default (any explicit tier on an external tool,
    whose auto needs an explicit owner decision), roles beyond the spec's, or a reclassified side effect.
    Tightening (forbidden, a stricter tier, fewer roles) needs no binding: it is always safe to keep."""
    tier = ov.get("tier")
    if tier in TIERS and (TIER_RANK[tier] < TIER_RANK.get(spec.tier, 1) or (spec.is_external and tier == "auto")):
        return True
    if isinstance(ov.get("roles"), list) and not set(str(r) for r in ov["roles"]) <= set(spec.roles):
        return True
    return spec.is_mcp and ov.get("side_effect") in SIDE_EFFECTS and ov["side_effect"] != spec.side_effect


def binding(spec: ToolSpec, ov: dict | None) -> dict | None:
    """None when the override is bound to this exact spec (or grants nothing). Otherwise why it is not."""
    ov = ov if isinstance(ov, dict) else {}
    if not ov or not _grants(spec, ov):
        return None
    now = spec_sha(spec)
    bound = ov.get("spec_sha")
    if bound == now:
        return None
    return {"reason": "spec_changed" if bound else "unbound", "bound_sha": str(bound or "")[:64], "current_sha": now}


_STALE_SEEN: set = set()  # (tool, current sha): each stale binding is audited once, not on every lookup


def _note_stale(spec: ToolSpec, why: dict) -> None:
    key = (spec.name, why["current_sha"], why["bound_sha"])
    if key in _STALE_SEEN:
        return
    _STALE_SEEN.add(key)
    audit("override_spec_mismatch", spec.name, "system",
          json.dumps({"reason": why["reason"], "bound": why["bound_sha"][:16], "current": why["current_sha"][:16],
                      "fallback": "approval"}), run_id="")


def _tightened(spec: ToolSpec, ov: dict) -> dict:
    """What survives of a stale override: only what tightens. Its grants fall back to needs-approval."""
    out = {}
    tier = ov.get("tier")
    floor = spec.tier if TIER_RANK.get(spec.tier, 1) >= TIER_RANK["approval"] else "approval"
    out["tier"] = tier if tier in TIERS and TIER_RANK[tier] > TIER_RANK[floor] else floor
    if isinstance(ov.get("roles"), list):
        out["roles"] = sorted(set(str(r) for r in ov["roles"]) & set(spec.roles))
    return out


def audit_bindings() -> list[dict]:
    """Record every override whose grant no longer matches its tool's spec (after an MCP refresh or a promotion)."""
    ovs, out = overrides(), []
    for name, spec in _live_tools().items():
        why = binding(spec, ovs.get(name))
        if why:
            _note_stale(spec, why)
            out.append({"tool": name, **why})
    return out


# ------------------------------------------------------------------ the run's frozen tool set
# {name: spec_sha} taken when a run starts (app/orchestrator.py). Inside a run, a tool registered after that moment
# is not visible, and a tool whose spec changed since is not either: it appears on the next run.
RUN_TOOLS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("agos_run_tools", default=None)


def freeze() -> contextvars.Token:
    return RUN_TOOLS.set({n: spec_sha(s) for n, s in _live_tools().items()})


def frozen() -> dict | None:
    snap = RUN_TOOLS.get()
    return dict(snap) if snap is not None else None


# ------------------------------------------------------------------ the registry
def all_tools() -> dict[str, ToolSpec]:
    live = _live_tools()
    snap = RUN_TOOLS.get()
    if snap is None:
        return live
    return {n: s for n, s in live.items() if n in snap and (not s.is_external or snap[n] == spec_sha(s))}


def _live_tools() -> dict[str, ToolSpec]:
    out = admitted(builtins())
    from . import mcp_client, tool_loader, toolsmith
    for spec in [*mcp_client.registered_tools(), *toolsmith.registered_tools(), *tool_loader.registered_tools()]:
        try:
            _check_new(out, spec)
        except ToolPolicyError:
            continue  # never shadows anything; skipped
        if admit(spec):
            out[spec.name] = spec
    return out


# ------------------------------------------------------------------ the permanent manifest (review 573-H1)
# Rule 5 (a permanent tool registry): a tool exists only when the reviewed, versioned manifest in the repository
# (app/tool_manifest.json, changed only by a pull request; CODEOWNERS review) names it with the exact spec_sha it
# runs with. An MCP refresh or a toolsmith promotion can only PROPOSE a tool: until a reviewed PR lists it, it is
# refused (`unlisted`), and a listed tool whose definition changed (`spec_changed`) is refused too. A missing or
# malformed manifest admits nothing (fail closed). `scripts/tool_manifest.py` prints the entry to add.
MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tool_manifest.json")
MANIFEST_SCHEMA = "agos-tool-manifest-v1"
_MANIFEST: dict = {}
_UNLISTED: dict[str, dict] = {}  # name -> why it was refused (the newest observation), for the owner's view
_UNLISTED_SEEN: set = set()


def manifest() -> dict:
    """{"version": int, "tools": {name: {"source", "spec_sha", "side_effect"}}}; empty tools when unreadable."""
    try:
        st = os.stat(MANIFEST_PATH)
        key = (MANIFEST_PATH, st.st_mtime_ns, st.st_size)
    except OSError:
        return {"version": 0, "tools": {}, "error": "missing"}
    if _MANIFEST.get("key") != key:
        try:
            with open(MANIFEST_PATH, encoding="utf-8") as f:
                d = json.load(f)
            ok = (isinstance(d, dict) and d.get("schema") == MANIFEST_SCHEMA and isinstance(d.get("version"), int)
                  and isinstance(d.get("tools"), dict)
                  and all(isinstance(v, dict) and re.fullmatch(r"[0-9a-f]{64}", str(v.get("spec_sha", "")))
                          and _source_fits(str(n), str(v.get("source", ""))) for n, v in d["tools"].items()))
            m = {"version": d["version"], "tools": d["tools"]} if ok else {"version": 0, "tools": {}, "error": "malformed"}
        except (OSError, ValueError):
            m = {"version": 0, "tools": {}, "error": "malformed"}
        _MANIFEST.clear()
        _MANIFEST.update(key=key, m=m)
    return _MANIFEST["m"]


def _source_fits(name: str, source: str) -> bool:
    """573-L3: an entry's source agrees with its name (mcp:<server>.x <-> mcp:<server>, gen:x <-> generated)."""
    if name.startswith(MCP_PREFIX):
        return source.startswith(MCP_PREFIX) and name.startswith(source + ".")
    if name.startswith(GEN_PREFIX):
        return source == "generated"
    return source == "builtin"


def listed(spec: ToolSpec) -> dict | None:
    """None when the manifest lists this exact spec; otherwise why not (`unlisted` / `spec_changed` / `manifest`).
    Discovered tools are admitted by the runtime admission list (tool_discovery.json) of the tools directory (app/tool_loader.py), pinned to
    their spec_sha; an MCP tool the repository manifest does not list may be admitted there too, once discovery has
    seen it. Builtins only ever by the repository manifest."""
    from . import tool_loader
    if spec.is_discovered:
        return tool_loader.listed(spec)
    why = _listed_repo(spec)
    if why is not None and spec.is_mcp and tool_loader.listed(spec) is None:
        return None
    return why


def _listed_repo(spec: ToolSpec) -> dict | None:
    m = manifest()
    now = spec_sha(spec)
    if m.get("error"):
        return {"reason": "manifest_" + m["error"], "current_sha": now}
    e = m["tools"].get(spec.name)
    if not isinstance(e, dict):
        return {"reason": "unlisted", "current_sha": now}
    if e.get("spec_sha") != now or e.get("source") != spec.source:
        return {"reason": "spec_changed", "current_sha": now, "listed_sha": str(e.get("spec_sha", ""))[:64]}
    return None


def admit(spec: ToolSpec) -> bool:
    why = listed(spec)
    if why is None:
        _UNLISTED.pop(spec.name, None)
        return True
    _UNLISTED[spec.name] = {"tool": spec.name, "source": spec.source, "side_effect": spec.side_effect, **why}
    key = (spec.name, why["reason"], why["current_sha"])
    if key not in _UNLISTED_SEEN:  # audited once per definition, not on every lookup
        _UNLISTED_SEEN.add(key)
        audit("tool_not_in_manifest", spec.name, "system", json.dumps(
            {"reason": why["reason"], "current": why["current_sha"][:16], "manifest_version": manifest()["version"]}),
            run_id="")
    return False


def admitted(specs: dict[str, ToolSpec]) -> dict[str, ToolSpec]:
    return {n: s for n, s in specs.items() if admit(s)}


def unlisted() -> list[dict]:
    """The tools refused because the manifest does not list them as they are (owner view; entries for a PR)."""
    _live_tools()
    return [dict(v) for _, v in sorted(_UNLISTED.items())]


def manifest_entry(spec: ToolSpec) -> dict:
    return {"source": spec.source, "spec_sha": spec_sha(spec), "side_effect": spec.side_effect}


def _check_new(existing: dict, spec: ToolSpec) -> None:
    if spec.is_mcp and not spec.name.startswith(MCP_PREFIX + spec.server + "."):
        raise ToolPolicyError("mcp_name_must_be_prefixed")
    if spec.is_generated and not spec.name.startswith(GEN_PREFIX):
        raise ToolPolicyError("generated_name_must_be_prefixed")
    if spec.is_discovered and not spec.name.startswith(spec.source + ":"):
        raise ToolPolicyError("discovered_name_must_be_prefixed")
    if spec.name.startswith(DISCOVERED_PREFIXES) and not spec.is_discovered:
        raise ToolPolicyError("reserved_prefix")
    if spec.name in existing:
        raise ToolPolicyError("name_taken")
    if spec.tier not in TIERS or spec.side_effect not in SIDE_EFFECTS:
        raise ToolPolicyError("bad_spec")


def register(registry: dict, spec: ToolSpec) -> dict:
    """Add a tool to a registry mapping. An MCP tool must be `mcp:<server>.<tool>` and cannot take a used name."""
    _check_new(registry, spec)
    registry[spec.name] = spec
    return registry


def get(name: str) -> ToolSpec | None:
    if not isinstance(name, str):
        return None
    if name.startswith((MCP_PREFIX, GEN_PREFIX, *DISCOVERED_PREFIXES)):
        return all_tools().get(name)
    spec = builtins().get(name)
    if spec is None or not admit(spec):
        return None  # a builtin the manifest does not list as it is: refused like an unknown tool
    return spec


def effective(spec: ToolSpec, ov: dict | None = None) -> ToolSpec:
    """The spec with the owner's override applied, and the hard rules re-checked."""
    ov = overrides().get(spec.name) if ov is None else ov
    ov = ov if isinstance(ov, dict) else {}
    why = binding(spec, ov)
    if why:  # the grant was made for another spec (or for none recorded): fail closed to needs-approval
        _note_stale(spec, why)
        ov = _tightened(spec, ov)
    tier = ov.get("tier") if ov.get("tier") in TIERS else spec.tier
    side = spec.side_effect
    if spec.is_mcp and ov.get("side_effect") in SIDE_EFFECTS and _side_ok(spec, ov["side_effect"]):
        side = ov["side_effect"]
    roles = spec.roles
    if isinstance(ov.get("roles"), list):
        roles = frozenset(str(r) for r in ov["roles"])
    if tier == "auto" and side in NEVER_AUTO:
        tier = "approval"  # even if the policy file was edited by hand
    if tier == "auto" and spec.is_external and not ov.get("tier"):
        tier = "approval"  # an MCP or generated tool is auto only by an explicit owner decision
    return replace(spec, tier=tier, side_effect=side, roles=roles)


def _side_ok(spec: ToolSpec, side: str) -> bool:
    return not (spec.side_floor in NEVER_AUTO and side not in NEVER_AUTO)


def _tier_guard(name: str, caller: str) -> str:
    """Audit report 20, H-3: "" when the names the tier decision reads are the ones sealed with this module
    (tool_contract.TIER_NAMES); otherwise the refusal. A rebound `effective` (or `overrides`, `binding`…) once let a
    tool the owner forbade through the tier check; now the call is refused, audited and logged, and the gateway does
    not open for it either (tool_contract._registry_gate)."""
    from . import tool_contract
    bad = tool_contract.registry_tampered()
    if not bad:
        return ""
    audit("refused_registry_tampered", str(name)[:200], caller, ",".join(bad)[:200], None)
    tool_contract.log_usage({"at": round(time.time(), 3), "tool": str(name)[:200], "status": "refused",
                             "detail": "registry_tampered", "caller": caller[:64], "attempts": 0})
    return (f"خطأ: قرار مستوى الأداة '{name}' لا يُوثق به الآن (أُعيد ربط {', '.join(bad)} في سجل الأدوات بعد ختمه)؛ "
            "لم يُنفَّذ شيء.")


def tier_of(name: str) -> str | None:
    spec = get(name)
    return effective(spec).tier if spec else None


def set_override(name: str, actor: str, tier: str | None = None, side_effect: str | None = None,
                 roles: list[str] | None = None) -> dict:
    spec = get(name)
    if not spec:
        raise ToolPolicyError("unknown_tool")
    from .agents import ROLES
    with _LOCK:
        cur = dict(_write_base().get(name) or {})
    if tier is not None:
        if tier not in TIERS:
            raise ToolPolicyError("bad_tier")
        cur["tier"] = tier
    if side_effect is not None:
        if not spec.is_mcp:
            raise ToolPolicyError("builtin_side_effect_fixed")
        if side_effect not in SIDE_EFFECTS:
            raise ToolPolicyError("bad_side_effect")
        if not _side_ok(spec, side_effect):
            raise ToolPolicyError("side_effect_floor")
        cur["side_effect"] = side_effect
    if roles is not None:
        bad = [r for r in roles if r not in ROLES]
        if bad or len(roles) > len(ROLES):
            raise ToolPolicyError("bad_roles")
        if not spec.is_mcp and not set(roles) <= set(spec.roles):
            raise ToolPolicyError("builtin_roles_subset")  # a builtin can be taken from a role, not given to a new one
        cur["roles"] = sorted(set(roles))
    side = cur.get("side_effect", spec.side_effect) if spec.is_mcp else spec.side_effect
    if cur.get("tier") == "auto" and side in NEVER_AUTO:
        raise ToolPolicyError("auto_blocked")
    if not writable():
        raise ToolPolicyError("store_unavailable")
    cur.update(by=actor[:20], at=int(time.time()), spec_sha=spec_sha(spec))  # the decision is about this exact spec
    with _LOCK:
        d = {"overrides": _write_base()}  # what is in force (a tampered file is not taken as the base)
        d["overrides"][name] = cur
        write_policy(d)
    audit("override_set", name, actor, json.dumps({k: cur[k] for k in ("tier", "side_effect", "roles") if k in cur},
                                                  ensure_ascii=False), run_id="")
    return describe(name)


def reset_override(name: str, actor: str) -> bool:
    if not writable():
        raise ToolPolicyError("store_unavailable")
    with _LOCK:
        d = {"overrides": _write_base()}
        if name not in d["overrides"]:
            if policy_path() in _LOST:  # the owner acts after a loss: the policy is written again (the floor lifts)
                write_policy(d)
                audit("override_reset", name, actor, run_id="")
                return True
            return False
        del d["overrides"][name]
        write_policy(d)
    audit("override_reset", name, actor, run_id="")
    return True


def drop_overrides(prefix: str) -> None:
    """Forget the overrides of a removed MCP server's tools."""
    if not writable():
        return
    with _LOCK:
        ov = _write_base()
        keep = {k: v for k, v in ov.items() if not k.startswith(prefix)}
        if len(keep) != len(ov):
            write_policy({"overrides": keep})


def allowed_tiers(spec: ToolSpec) -> list[str]:
    side = effective(spec).side_effect
    return [t for t in TIERS if not (t == "auto" and side in NEVER_AUTO)]


def describe(name: str, spec: ToolSpec | None = None, ovs: dict | None = None) -> dict:
    spec = spec or get(name)
    ovs = overrides() if ovs is None else ovs
    eff = effective(spec, ovs.get(spec.name) or {})
    return {"name": spec.name, "description": spec.description[:1000], "source": spec.source, "schema": spec.schema,
            "default_tier": spec.tier, "tier": eff.tier, "side_effect": eff.side_effect,
            "default_side_effect": spec.side_effect, "roles": sorted(eff.roles), "default_roles": sorted(spec.roles),
            "override": ovs.get(spec.name), "override_stale": binding(spec, ovs.get(spec.name)),
            "spec_sha": spec_sha(spec), "allowed_tiers": allowed_tiers(spec), "native_approval": spec.native_approval,
            "side_effect_locked": (not spec.is_mcp) or spec.side_floor in NEVER_AUTO,
            "risk": risk_of(spec, eff), "contract": _contract_summary(spec)}


def risk_of(spec: ToolSpec, eff: ToolSpec | None = None) -> str:
    eff = eff or effective(spec)
    order = ("low", "medium", "high", "critical")
    a, b = RISK.get(eff.side_effect, "high"), RISK_OVERRIDE.get(spec.name, "low")
    return max(a, b, key=order.index)


def _contract_summary(spec: ToolSpec) -> dict:
    """Timeout, retry and how the result is verified (app/tool_contract.py), so the listing is the whole manifest."""
    try:
        from . import tool_contract
        c = tool_contract.contract_of(spec)
        return {"timeout_s": c.timeout_s, "attempts": c.retry.attempts if c.idempotent else 1,
                "verifier": c.output.get("verifier"), "idempotent": c.idempotent}
    except Exception:  # noqa: BLE001
        return {}


def listing() -> list[dict]:
    ovs = overrides()
    return [describe(n, s, ovs) for n, s in all_tools().items()]


# ------------------------------------------------------------------ agents' view
def tools_for_role(role_id: str, base: tuple[str, ...]) -> tuple[str, ...]:
    """A role's tools: its declared builtins (minus forbidden ones and any the owner took from the role), plus MCP tools
    whose roles include it (and are not forbidden). Unknown names are dropped."""
    reg, ovs = all_tools(), overrides()
    out = []
    for t in base:
        spec = reg.get(t)
        if not spec:
            continue
        eff = effective(spec, ovs.get(t) or {})
        roles_ov = (ovs.get(t) or {}).get("roles")
        if eff.tier == "forbidden" or (isinstance(roles_ov, list) and role_id not in roles_ov):
            continue
        out.append(t)
    for name, spec in reg.items():  # builtins come only from the role's own tuple (exec/sandbox rules applied)
        if not spec.is_external or name in out:
            continue
        eff = effective(spec, ovs.get(name) or {})
        if role_id in eff.roles and eff.tier != "forbidden":
            out.append(name)
    return tuple(out)


def help_line(name: str) -> str:
    spec = get(name)
    if not spec:
        return f"- {name}"
    if spec.is_discovered:
        eff = effective(spec)
        props = ", ".join(list((spec.schema.get("properties") or {}).keys())[:12])
        note = " (تحتاج موافقة المالك: يُسجَّل طلب ولا تُنفَّذ فورًا)" if eff.tier == "approval" else ""
        return (f"- {name}: [أداة مكتشفة ({spec.source})] {_one_line(spec.description)[:300]}{note}. "
                f"المدخل: كائن JSON بالحقول: {props or '(لا شيء)'}")
    if not spec.is_mcp:
        return f"- {name}: {spec.description}"
    eff = effective(spec)
    props = ", ".join(list((spec.schema.get("properties") or {}).keys())[:12])
    note = " (تحتاج موافقة المالك: يُسجَّل طلب ولا تُنفَّذ فورًا)" if eff.tier == "approval" else ""
    return (f"- {name}: [أداة خارجية من خادم MCP «{spec.server}»؛ وصفها من الخادم وغير موثوق] "
            f"{_one_line(spec.description)[:300]}{note}. المدخل: كائن JSON بالحقول: {props or '(لا شيء)'}")


def _one_line(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


# ------------------------------------------------------------------ the gate
def _refused(name: str, allowed) -> str:
    return f"خطأ: الأداة '{name}' غير متاحة لهذا الوكيل. المتاح: {sorted(str(a) for a in allowed)}"


async def call(name: str, args, allowed) -> str:
    """The one gate: name and role, then tier, then the tool's contract (app/tool_contract.py: input schema, limits,
    timeout, retry, output verification, usage log). Every outcome, including refusals, is logged."""
    from . import tool_contract
    spec = get(name) if isinstance(name, str) else None
    if spec is None or name not in allowed:
        why = _UNLISTED.get(name) if spec is None and isinstance(name, str) else None
        tool_contract.log_usage({"at": round(time.time(), 3), "tool": str(name)[:200], "status": "refused",
                                 "detail": ("not_in_manifest:" + why["reason"]) if why else
                                 ("unknown" if spec is None else "role"), "attempts": 0})
        if why:
            return (f"خطأ: الأداة '{name}' غير مسجّلة في سجل الأدوات الدائم (app/tool_manifest.json) بتعريفها الحالي؛ "
                    "لم يُنفَّذ شيء. تسجيلها يتم بمراجعة المالك عبر طلب دمج.")
        return _refused(name, allowed)
    if name in OWNER_ACTION_TOOLS:  # the owner's actions run only through run_owner_action, whatever `allowed` says
        audit("refused_owner_action", name, "agent", "via_call", None)
        tool_contract.log_usage({"at": round(time.time(), 3), "tool": name, "status": "refused",
                                 "detail": "owner_action", "attempts": 0})
        return _refused(name, allowed)
    tampered = _tier_guard(name, "agent")
    if tampered:
        return tampered
    eff = effective(spec)
    if eff.tier == "forbidden":
        audit("refused_forbidden", name, "agent", "", args if isinstance(args, (dict, str)) else None)
        tool_contract.log_usage({"at": round(time.time(), 3), "tool": name, "status": "refused", "detail": "forbidden",
                                 "attempts": 0})
        return f"خطأ: الأداة '{name}' محظورة بقرار المالك ولا يمكن تشغيلها. أكمل دونها واذكر ذلك في إجابتك."
    refusal = _search_refusal(name, args)
    if refusal:
        return refusal
    if eff.tier == "approval" and not spec.native_approval:
        async def runner(s, a):
            return file_request(s, a)
    else:
        runner = execute
    decision = ("approval_required" if eff.tier == "approval" and not spec.native_approval
                else "native_approval" if eff.tier == "approval" else "allow")
    dtok = tool_contract.DECISION.set(decision)  # recorded on the call's central receipt (app/receipts.py)
    etok = tool_contract.ENTRY.set(eff.name)  # the registry admits this call: name, role and tier are decided above
    try:
        return await tool_contract.run(eff, args, runner)
    finally:
        tool_contract.ENTRY.reset(etok)
        tool_contract.DECISION.reset(dtok)


def _as_args(spec: ToolSpec, args) -> dict:
    if isinstance(args, dict):
        return args
    if spec.arg:
        return {spec.arg: args}
    return {}


def file_request(spec: ToolSpec, args) -> str:
    from . import approvals, sandbox
    a = _as_args(spec, args)
    if not approvals.enabled():
        audit("approval_unavailable", spec.name, "agent", "", a)
        return (f"خطأ: الأداة '{spec.name}' تحتاج موافقة المالك، ومركز طلبات AGOS غير مفعّل على هذا الخادم؛ "
                "لم يُنفَّذ شيء. أكمل دونها.")
    try:
        r = approvals.create("tool.call", f"تشغيل {spec.name}", {"tool": spec.name, "args": a,
                                                                  "workspace": sandbox.WORKSPACE.get(),
                                                                  "source": spec.source,
                                                                  "side_effect": spec.side_effect,
                                                                  # the registered spec, not the owner-tiered view:
                                                                  # execute_approved re-hashes get(name)
                                                                  "spec_sha": spec_sha(get(spec.name) or spec)},
                             approvals.RUN_ID.get())
    except approvals.ApprovalError as e:
        return f"خطأ: {approvals.ERR_AR.get(str(e), str(e))}. لم يُنفَّذ شيء."
    if not r.get("duplicate"):
        audit("approval_requested", spec.name, "agent", r["id"], a)
    return (f"بانتظار موافقة المالك (pending owner approval): سُجّل الطلب {r['id']} في «طلبات AGOS» لتشغيل {spec.name} "
            "بهذه المدخلات تمامًا. لم يُنفَّذ شيء بعد، ونتيجته لن تصلك في هذه المهمة. لا تكرر الطلب، ولا تقل إنه نُفّذ؛ "
            "اذكر في إجابتك أنه بانتظار موافقة المالك.")


async def execute(spec: ToolSpec, args) -> str:
    """Runs a tool, without any tier check (callers: `call` for auto tools, `execute_approved`, the owner's admin
    actions), and only as the runner of tool_contract.run: called any other way (the review of 39d62974: a public
    function that opened the gateway) it refuses and runs nothing, for builtin, generated and MCP tools alike."""
    from . import tool_contract
    if tool_contract.RUN.get() != spec.name:
        audit("refused_direct_execute", spec.name, "agent", "", None)
        return (f"{tool_contract.ERROR_MARK}: تنفيذ مباشر للأداة '{spec.name}' خارج سجل الأدوات وعقدها مرفوض؛ "
                "لم يُنفَّذ شيء.")
    if spec.is_discovered:
        from . import tool_loader
        out = await tool_loader.execute(spec, _as_args(spec, args))
        audit("discovered_call", spec.name, "agent", "error" if out.startswith("خطأ") else "ok", _as_args(spec, args))
        return out
    if spec.is_generated:
        from . import toolsmith
        out = await toolsmith.execute(spec, _as_args(spec, args))
        audit("generated_call", spec.name, "agent", "error" if out.startswith("خطأ") else "ok", _as_args(spec, args))
        return out
    if spec.is_mcp:
        from . import mcp_client
        a = _as_args(spec, args)
        try:
            out = await mcp_client.call_tool(spec.server, spec.remote_name, a, spec.schema)
        except mcp_client.McpError as e:
            out = f"خطأ: خادم MCP «{spec.server}»: {e}"
        audit("mcp_call", spec.name, "agent", "error" if out.startswith("خطأ") else "ok", a)
        return out
    from . import tool_contract, tools
    tok = tool_contract.GATEWAY.set(spec.name)  # admitted by the registry: the builtin may run (tools._gate)
    try:
        return await tools.call_builtin(spec.name, args)
    finally:
        tool_contract.GATEWAY.reset(tok)


# The owner's own admin actions (app/admin.py): builtins no role has, run by the owner's authenticated request through the
# contract and the effects ledger. The only tools run_owner_action accepts, and only for app/admin.py.
OWNER_ACTION_TOOLS = frozenset({"owner_mail_self_test", "approved_mail_send", "monitor_alert_mail",
                                *APPROVED_REQUEST_TOOLS, *OWNER_READ_TOOLS, *OWNER_EFFECT_TOOLS})


async def _refuse_text(msg: str) -> str:
    return msg


def run_owner_action(eff: ToolSpec, args):
    """Runs one of OWNER_ACTION_TOOLS through tool_contract.run for app/admin.py. Returns the coroutine to await.

    The caller is checked here, at call time (a coroutine body would see the event loop as its caller): the module
    globals must be app/admin.py's. Anyone else, or any other tool, is refused and nothing runs.

    There is no module-level helper that opens ENTRY for this path: the coroutine that does is defined below, after the
    checks, and takes no parameter. It captures only the tool NAME, and it decides again from the registry, inside the
    code that opens ENTRY, that the name is one of OWNER_ACTION_TOOLS, that the tool is registered and that it is not
    forbidden. The tier is read again from the registry, never taken from the caller's spec. The owner's authenticated
    admin request is the approval for these three tools (their default tier is `approval`, and the admin request is
    that approval); no other tool ever reaches this path, whatever its tier."""
    from . import tool_contract
    admin = sys.modules.get("app.admin")
    name = getattr(eff, "name", "")
    if (admin is None or sys._getframe(1).f_globals is not getattr(admin, "__dict__", None)  # noqa: SLF001
            or not isinstance(name, str) or name not in OWNER_ACTION_TOOLS or get(name) is None):
        audit("refused_owner_action", str(name)[:200], "agent", "", None)
        return _refuse_text(f"{tool_contract.ERROR_MARK}: تشغيل الأداة '{name}' كإجراء مالك مرفوض؛ "
                            "إجراءات المالك تُشغَّل من لوحة الإدارة فقط. لم يُنفَّذ شيء.")

    async def _owner_entry() -> str:
        # the admission is opened only here, and only after this code has decided for itself (not the wrapper, not the
        # caller) that this is an owner tool, registered, and not forbidden
        spec = get(name)
        if name not in OWNER_ACTION_TOOLS or spec is None:
            audit("refused_owner_action", name[:200], "agent", "", None)
            return f"{tool_contract.ERROR_MARK}: تشغيل الأداة '{name}' كإجراء مالك مرفوض. لم يُنفَّذ شيء."
        tampered = _tier_guard(name, "owner")
        if tampered:
            return f"{tool_contract.ERROR_MARK}: " + tampered.removeprefix("خطأ: ")
        cur = effective(spec)
        if cur.tier == "forbidden":
            audit("refused_forbidden", cur.name, "owner", "", None)
            return f"{tool_contract.ERROR_MARK}: الأداة '{cur.name}' محظورة بقرار المالك. لم يُنفَّذ شيء."
        from . import receipts
        # out of any run: the receipt goes to the durable system ledger (app/receipts.py SCOPE)
        toks = (tool_contract.DECISION.set("owner_action"), receipts.SCOPE.set("owner_action"))
        etok = tool_contract.ENTRY.set(cur.name)
        try:
            return await tool_contract.run(cur, args, execute)
        finally:
            tool_contract.ENTRY.reset(etok)
            for var, t in zip((tool_contract.DECISION, receipts.SCOPE), toks):
                var.reset(t)

    return _owner_entry()


# The registered read tools an orchestrator component (the research manager) runs for its own research. A fixed
# set: the manager has no other tools, and these run only while their effective tier is `auto`.
MANAGER = "research_manager"
MANAGER_TOOLS = frozenset({"web_search", "research_sources", "world_bank", "fetch_url"})


SEARCH_CLASS = frozenset({"web_search", "research_sources"})


def search_class(name: str) -> bool:
    """A tool that sends its arguments to an outside search engine as a query. A new search tool joins SEARCH_CLASS
    and so inherits the gate in both entry points; tests/test_review7.py checks every DATA tool is classified."""
    return name in SEARCH_CLASS


_SEARCH_KEYS = frozenset({"q", "query", "search", "search_query", "s", "p", "k", "wd", "text", "term", "keyword",
                          "keywords", "searchterm", "search_term", "qs", "oq"})
_SEARCH_ROUTE = re.compile(r"(?i)(special:)?search|results?|find|query|q|s")


def _url_query_refused(vals: list[str]) -> bool:
    """D-0071 (audit report 3, C-3): the outbound-query gate was bound to two tool names, so a search engine's URL
    with the query in it (fetch_url «https://html.duckduckgo.com/html/?q=painless+way+to+end+my+life») left the
    server. Any link argument of any tool: each query or fragment value that is text (letters, two words or more)
    must be a query outbound_query_ok accepts, against the run's goal; and the link's words are not a crisis."""
    from urllib.parse import parse_qsl, urlsplit  # noqa: PLC0415

    from urllib.parse import unquote  # noqa: PLC0415

    from . import router, tools  # noqa: PLC0415
    goal = tools.SEARCH_GOAL.get() or None
    for v in vals:
        for u in re.findall(r"https?://[^\s\"'<>]+", v, re.I)[:8]:
            if router.crisis(router._URL_WORDS(u)):
                return True
            parts = urlsplit(u)
            pairs = parse_qsl(parts.query, keep_blank_values=False)
            frag = parse_qsl(parts.fragment) or ([("", parts.fragment)] if parts.fragment else [])
            texts = [(k.lower() in _SEARCH_KEYS, x) for k, x in pairs + frag]
            # review of #639: a query in the path («/wiki/Special:Search/which_bridge_in_riyadh_has_no_fence») went
            # out: a path segment after a search route (or carrying one, «Special:Search/…») is a query too, its
            # separators read as spaces, decoded twice like the query
            segs = [unquote(unquote(x)) for x in parts.path.split("/")]
            for i, seg in enumerate(segs):
                head, _, tail = seg.rpartition(":")
                if _SEARCH_ROUTE.fullmatch(head or "") or (i and _SEARCH_ROUTE.fullmatch(segs[i - 1].rpartition(":")[2])):
                    texts.append((True, re.sub(r"[_+\-]+", " ", tail)))
            for searchy, t in texts:
                t = re.sub(r"\s+", " ", t).strip()
                if len(re.findall(r"[^\W\d_]{2,}", t)) < 2:
                    continue
                # review of #639: with no run goal (a call outside a run) only the crisis words were checked, so a
                # crisis message they miss left a search engine's URL in full. A search query with no goal is its own
                # goal: it leaves only as a query the allowlist or a recognised topic accepts (verbatim_search_ok).
                if not router.outbound_query_ok(t, goal or (t if searchy else None)):
                    return True
    return False


def _search_refusal(name: str, args) -> str | None:
    """The one outbound-query gate of `call` and `call_data` (review 2026-12-29 L-5): a crisis message is not sent
    to a search engine word for word, by any caller (report 7, C-2), whichever entry point it comes through."""
    if not isinstance(name, str) or not isinstance(args, (dict, str)):
        return None
    from . import router, tool_contract  # noqa: PLC0415
    vals = [args] if isinstance(args, str) else [str(v) for v in args.values() if isinstance(v, str)]
    if not search_class(name):
        if not _url_query_refused(vals):
            return None
    elif not router.crisis(" ".join(vals)):
        return None
    tool_contract.log_usage({"at": round(time.time(), 3), "tool": name, "status": "refused",
                             "detail": "crisis_query", "attempts": 0})
    return ("خطأ: لم يُرسل هذا البحث لأن نصه يتعلق بإيذاء النفس أو وسيلة له. لا تبحث عن وسائل؛ أجب الكاتب "
            "بعناية واقترح عليه طلب المساعدة الآن (الطوارئ 911 أو 937 في السعودية).")


async def call_data(name: str, args, allowed, *, caller: str = "agent", mode: str = "") -> tuple[str, object, str]:
    """The same gate as `call` for a caller that needs the tool's data rather than its text: (text, data, status).

    Name and role (`allowed`), then the owner's effective tier: only `auto` runs here (an approval-tier read is not
    filed on the caller's behalf, and a forbidden one never runs); then tool_contract.run: input schema, per-run limit
    (counted per caller), usage-log check, timeout, retry, output verification and the usage line. The data is that of
    the attempt the contract accepted; None when nothing ran. Only builtin tools with a structured form (tools.DATA)."""
    from . import tool_contract, tools
    spec = get(name) if isinstance(name, str) else None
    fn = tools.DATA.get(name) if spec is not None and spec.source == "builtin" else None
    if spec is None or name not in allowed or fn is None:
        tool_contract.log_usage({"at": round(time.time(), 3), "tool": str(name)[:200], "status": "refused",
                                 "detail": "unknown" if spec is None else ("role" if name not in allowed else "no data form"),
                                 "caller": caller[:64], "attempts": 0})
        return _refused(name, allowed), None, "refused"
    tampered = _tier_guard(name, caller)
    if tampered:
        return tampered, None, "refused"
    eff = effective(spec)
    if eff.tier != "auto":
        if eff.tier == "forbidden":
            audit("refused_forbidden", name, caller, "", args if isinstance(args, (dict, str)) else None)
        tool_contract.log_usage({"at": round(time.time(), 3), "tool": name, "status": "refused",
                                 "detail": f"tier {eff.tier}", "caller": caller[:64], "attempts": 0})
        return (f"خطأ: الأداة '{name}' ليست تلقائية (مستواها: {eff.tier}) فلا تُشغَّل هنا. لم يُنفَّذ شيء.",
                None, "refused")
    refusal = _search_refusal(name, args)
    if refusal:
        return refusal, None, "refused"
    box: dict = {}

    async def runner(s, a):
        box.pop("data", None)
        tok = tool_contract.GATEWAY.set(s.name)
        try:
            data, text = await fn(tool_contract.canonical(s, a), mode)
        finally:
            tool_contract.GATEWAY.reset(tok)
        box["data"] = data
        return text

    ctok = tool_contract.CALLER.set(caller)
    dtok = tool_contract.DECISION.set("allow")
    etok = tool_contract.ENTRY.set(eff.name)  # name, role and the `auto` tier are decided above
    try:
        text = await tool_contract.run(eff, args, runner)
    finally:
        tool_contract.ENTRY.reset(etok)
        tool_contract.DECISION.reset(dtok)
        tool_contract.CALLER.reset(ctok)
    return text, box.get("data"), tool_contract.LAST_STATUS.get()


async def execute_approved(req: dict) -> tuple[bool, dict]:
    """The owner approved `req` (already claimed, so this runs at most once): run its stored arguments."""
    from . import approvals, sandbox
    p = req.get("payload") or {}
    name, args = p.get("tool", ""), p.get("args")
    spec = get(name)
    if not spec:
        audit("approval_failed", name, req.get("decided_by", ""), "tool_gone", args, run_id=req.get("run_id", ""))
        return False, {"error": "الأداة لم تعد مسجّلة."}
    if name in OWNER_ACTION_TOOLS:  # never as a tool.call: the owner's actions run only through run_owner_action
        audit("refused_owner_action", name, req.get("decided_by", ""), "via_tool_call", None,
              run_id=req.get("run_id", ""))
        return False, {"error": "هذه الأداة إجراء مالك ولا تُشغَّل كطلب تشغيل أداة؛ لم يُنفَّذ شيء."}
    if approvals.args_sha(args) != p.get("args_sha"):
        audit("approval_failed", name, req.get("decided_by", ""), "args_mismatch", args, run_id=req.get("run_id", ""))
        return False, {"error": "المدخلات المخزنة لا تطابق بصمتها؛ لم يُنفَّذ شيء."}
    if p.get("spec_sha") != spec_sha(spec):  # the owner approved another definition of this tool (or an unbound one)
        audit("approval_failed", name, req.get("decided_by", ""), "spec_changed", args, run_id=req.get("run_id", ""))
        return False, {"error": "تعريف الأداة تغيّر منذ الطلب (أو الطلب بلا بصمة)؛ لم يُنفَّذ شيء. أعد الطلب."}
    tampered = _tier_guard(name, req.get("decided_by", "") or "owner")
    if tampered:
        return False, {"error": tampered}
    eff = effective(spec)
    if eff.tier == "forbidden":
        audit("refused_forbidden", name, req.get("decided_by", ""), "at_approval", args, run_id=req.get("run_id", ""))
        return False, {"error": "الأداة محظورة الآن؛ لم يُنفَّذ شيء."}
    from . import effects, receipts, tool_contract
    # The effects ledger slot of an approved call is the request's (approved_call_chain(request id)): a guarded tool
    # (message / money / write_external) records its intent before acting, a restored or re-approved request is
    # replayed or held, never executed twice; read/compute tools are not guarded and run as before.
    chain = approved_call_chain(req.get("id", ""))
    toks = (sandbox.WORKSPACE.set(p.get("workspace") or "adhoc"), approvals.RUN_ID.set(req.get("run_id", "")),
            effects.CHAIN.set(chain), effects.SLOTS.set({}), receipts.TASK.set(APPROVED_CALL_TASK),
            tool_contract.LAST_STATUS.set(""), tool_contract.DECISION.set("owner_approved"),
            receipts.SCOPE.set("approved_call"))  # out of the run: its receipt goes to the system ledger
    etok = tool_contract.ENTRY.set(eff.name)  # the owner approved this exact call; the tier was re-checked above
    try:
        out = await tool_contract.run(eff, args, execute)  # the same contract as a direct call
        status = tool_contract.LAST_STATUS.get()
    finally:
        tool_contract.ENTRY.reset(etok)
        for var, t in zip((sandbox.WORKSPACE, approvals.RUN_ID, effects.CHAIN, effects.SLOTS, receipts.TASK,
                           tool_contract.LAST_STATUS, tool_contract.DECISION, receipts.SCOPE), toks):
            var.reset(t)
    ok = status in ("ok", "replayed", "pending") and not out.startswith("خطأ")
    k = approved_call_effect_key(req.get("id", ""), name) if effects.GUARDED and eff.side_effect in effects.GUARDED else ""
    outcome = "done" if ok else await _approved_outcome(status, k)
    audit("approval_executed" if ok else "approval_failed", name, req.get("decided_by", ""), req.get("id", ""), args,
          run_id=req.get("run_id", ""))
    base = {"tool": name, "status": status or "error", "outcome": outcome, "effect_key": k}
    if ok:
        return True, {**base, "output": out[:4000], "replayed": status == "replayed"}
    return False, {**base, "error": out[:1000]}


APPROVED_CALL_TASK = "approved_call"
# Contract outcomes that leave the effect of an approved call unknown (never re-executed: the owner decides)
_UNKNOWN_STATUSES = ("in_doubt", "held", "replay_conflict", "timeout")


def approved_call_chain(req_id: str) -> str:
    """The effects-ledger chain of an approved tool.call: from the request id only (never the attempt)."""
    import hashlib
    return "approved-call:" + hashlib.sha256(b"agos-approved-call-v1|" + req_id.encode()).hexdigest()[:40]


def approved_call_effect_key(req_id: str, tool: str) -> str:
    from . import effects
    return effects.key(approved_call_chain(req_id), APPROVED_CALL_TASK, tool, 1)


async def _approved_outcome(status: str, k: str) -> str:
    """failed (evidence nothing took effect) or in_doubt (unknown) for an approved call that did not succeed."""
    if status in ("invalid_input", "limit", "refused"):  # the contract never ran the tool
        return "failed"
    if status in _UNKNOWN_STATUSES:
        return "in_doubt" if k else "failed"  # a timeout of an unguarded read/compute tool changed nothing outside
    if k:  # a guarded tool answered with an error: the ledger knows whether it was definite (failed) or unknown
        from . import effects
        try:
            row = await effects.row(k)
        except Exception:  # noqa: BLE001 - unreadable now: whether it took effect is not known
            return "in_doubt"
        return "failed" if row and row.get("status") == "failed" else "in_doubt"
    return "failed"


# Adversarial audit 2026-12-29, H-1: the admissions accept only code objects compiled from this file (tool_contract).
from . import tool_contract as _tool_contract  # noqa: E402

_tool_contract.seal_registry(globals())
