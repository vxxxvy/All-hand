"""JSON schemata for the text & data utility tools.

One schema per registered name; each field is a short string (validated by the
contract before anything runs). Schema = input contract; the functions keep
independent guards as defense in depth.
"""
from __future__ import annotations

_S = lambda lo, hi: {"type": "string", "minLength": lo, "maxLength": hi}

S: dict[str, dict] = {
    "slugify": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 2000)}},
    "word_count": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "reverse_string": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "palindrome_check": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "anagram_check": {"type": "object", "required": ["a", "b"], "properties": {"a": _S(1, 20000), "b": _S(1, 20000)}},
    "base64_encode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "base64_decode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "hex_encode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "hex_decode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "url_encode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "url_decode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "json_validate": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "json_pretty": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "csv_to_table": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "md5_hash": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "sha1_hash": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "sha256_hash": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "uuid_generate": {"type": "object", "required": [], "properties": {}},
    "luhn_check": {"type": "object", "required": ["number"], "properties": {"number": _S(1, 40)}},
    "isbn_check": {"type": "object", "required": ["isbn"], "properties": {"isbn": _S(1, 40)}},
    "password_strength": {"type": "object", "required": ["password"], "properties": {"password": _S(1, 2000)}},
    "case_convert": {"type": "object", "required": ["text", "case"], "properties": {"text": _S(1, 20000), "case": _S(1, 20)}},
    "truncate_text": {"type": "object", "required": ["text", "length"], "properties": {"text": _S(1, 20000), "length": _S(1, 8)}},
    "extract_urls": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "extract_emails": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "levenshtein": {"type": "object", "required": ["a", "b"], "properties": {"a": _S(1, 20000), "b": _S(1, 20000)}},
    "rot13": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "caesar_cipher": {"type": "object", "required": ["text", "shift"], "properties": {"text": _S(1, 20000), "shift": _S(1, 8)}},
    "morse_encode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "morse_decode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "binary_encode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
    "binary_decode": {"type": "object", "required": ["text"], "properties": {"text": _S(1, 20000)}},
}
