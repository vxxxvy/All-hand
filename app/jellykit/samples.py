"""Sample inputs for every jellykit tool: used by app/fleet.py to run all of them in one pass."""
import base64 as _b64
import hashlib as _hl
import hmac as _hm


def _b64u(b: bytes) -> str:
    return _b64.urlsafe_b64encode(b).rstrip(b"=").decode()


# a throwaway HS256 token for jwt_decode, signed at import with a dummy key (no token literal in the source)
_h, _p = _b64u(b'{"alg":"HS256","typ":"JWT"}'), _b64u(b'{"sub":"1","name":"sample"}')
_SAMPLE_JWT = f"{_h}.{_p}." + _b64u(_hm.new(b"sample", f"{_h}.{_p}".encode(), _hl.sha256).digest())

D = {"text": "Hello World 123, مرحبا بالعالم. Visit https://example.com/a?b=1 or mail a@b.co #tag @user +966501234567",
     "a": "12", "b": "8", "c": "-20", "value": "100", "from": "m", "to": "ft", "mode": "", "rate": "5", "years": "3",
     "price": "50", "url": "https://github.com/vxxxvy/All-hand?utm_source=x&utm_medium=y", "principal": "100000",
     "percent": "15", "json": '{"a":{"b":1,"c":[1,2]},"d":"x"}', "numbers": "3, 5, 7, 9, 11", "n": "10",
     "hours": "2", "annual_rate": "5", "width": "1920", "height": "1080", "spend": "500", "date": "2026-12-21",
     "cost": "40", "amount": "1500", "values": "1,2,3", "token": _SAMPLE_JWT,
     "seconds": "30", "number": "4539578763621486", "minutes": "45", "items": "apple, banana, cherry", "impressions": "10000",
     "header": '{"alg":"HS256","typ":"JWT"}', "end": "2000", "days": "22", "columns": "id,name", "clicks": "250", "bill": "300",
     "base": "10", "x": "1000", "weights": "1,1,2", "weight": "75", "watts": "1500", "visitors": "2000", "variable": "20",
     "units": "100", "type": "feat", "timestamp": "1797799682", "times": "12", "target_annual": "200000", "target": "50000",
     "table": "users", "summary": "add offline mode", "style": "bold", "start": "1", "source": "telegram", "sides": "6",
     "shift": "3", "secret": "s3cret", "sale": "10000", "rows": "1,Ali\n2,Sara", "revenue": "2000", "query": "a=1&b=two",
     "quantity": "4", "people": "4", "payload": '{"sub":"1","name":"x"}', "path": "$.a.b", "password": "Tr0ub4dor&3xY!",
     "isbn": "9780306406157", "fixed": "10000", "dice": "2", "case": "snake", "conversions": "50", "cidr": "10.0.0.0/24",
     "begin": "1000", "code": "404", "ext": "pdf", "find": "World", "n1": "1", "d1": "2", "n2": "1", "d2": "3",
     "distance": "100", "efficiency": "12", "exponent": "3", "diagonal_inches": "15.6", "container": "1200", "gap": "24",
     "gain": "1500", "monthly": "9000", "min": "1", "max": "100", "kind": "length", "medium": "social", "campaign": "launch",
     "min_size": "16", "max_size": "24", "min_width": "320", "max_width": "1280", "length": "10", "column": "1", "dice_": ""}
O = {
 "base64_decode": {"text": "SGVsbG8="}, "hex_decode": {"text": "48656c6c6f"}, "binary_decode": {"text": "01001000 01101001"},
 "morse_decode": {"text": ".... .."}, "url_decode": {"text": "a%20b%26c"}, "url_decoder": {"text": "a%20b%26c"},
 "html_decode": {"text": "&lt;b&gt;x&amp;y"}, "json_unescape": {"text": '"a\\nb"'}, "json_unflatten": {"text": "a.b: 1\na.c: 2"},
 "json_validate": {"text": '{"a":1}'}, "json_validator": {"text": '{"a":1}'}, "json_pretty": {"text": '{"a":1}'},
 "json_formatter": {"text": '{"a":1}'}, "json_minifier": {"text": '{ "a" : 1 }'}, "json_sort_keys": {"text": '{"b":1,"a":2}'},
 "json_diff": {"a": '{"a":1,"b":2}', "b": '{"a":1,"b":3}'}, "json_to_csv": {"json": '[{"a":1,"b":2},{"a":3,"b":4}]'},
 "json_to_tsv": {"json": '[{"a":1,"b":2}]'}, "yaml_to_json": {"text": "a: 1\nb: [x, y]"},
 "csv_to_json": {"text": "a,b\n1,2"}, "csv_to_table": {"text": "a,b\n1,2"}, "csv_to_tsv": {"text": "a,b\n1,2"},
 "csv_formatter": {"text": "a,b\n1,2"}, "csv_delimiter_converter": {"text": "a,b\n1,2", "from": ",", "to": ";"},
 "csv_split_column": {"text": "Ali Hasan\nSara Ali", "column": "1", "separator": " "}, "tsv_to_csv": {"text": "a\tb\n1\t2"},
 "area_converter": {"value": "100", "from": "m2", "to": "ft2"}, "bytes_converter": {"value": "1", "from": "GB", "to": "MB"},
 "speed_converter": {"value": "100", "from": "km/h", "to": "mph"}, "temperature_converter": {"value": "100", "from": "C", "to": "F"},
 "volume_converter": {"value": "1", "from": "l", "to": "ml"}, "weight_converter": {"value": "1", "from": "kg", "to": "lb"},
 "number_base_converter": {"value": "255", "from": "10", "to": "16"}, "unit_converter": {"kind": "length", "value": "1", "from": "km", "to": "m"},
 "date_difference": {"from": "2026-01-01", "to": "2026-12-21"}, "working_days": {"from": "2026-12-01", "to": "2026-12-31"},
 "percentage_change": {"from": "80", "to": "100"}, "semver_compare": {"a": "1.2.3", "b": "1.10.0"},
 "text_diff": {"a": "a\nb\nc", "b": "a\nB\nc"}, "levenshtein": {"a": "kitten", "b": "sitting"}, "anagram_check": {"a": "listen", "b": "silent"},
 "ip_range_to_cidr": {"start": "10.0.0.0", "end": "10.0.0.255"}, "markdown_toc": {"text": "# A\n## B\n### C"},
 "sql_formatter": {"text": "select a,b from t where x=1"}, "sql_minifier": {"text": "SELECT a\n FROM t"},
 "sql_in_clause": {"values": "1,2,3"}, "sql_insert_generator": {"table": "users", "columns": "id,name", "rows": "1,Ali\n2,Sara"},
 "strip_html_tags": {"text": "<p>Hi <b>there</b></p>"}, "github_url_parser": {"url": "https://github.com/vxxxvy/All-hand/blob/main/app/main.py"},
 "url_parser": {"url": "https://u.example.com:8443/p/q?a=1#f"}, "utm_cleaner": {"url": "https://x.com/?utm_source=a&id=2"},
 "url_cleaner": {"url": "https://x.com/?utm_source=a&id=2"}, "timestamp_converter": {"timestamp": "1797799682"},
 "add_days": {"date": "2026-12-21", "days": "10"}, "week_number": {"date": "2026-12-21"}, "unix_timestamp": {"date": "2026-12-21"},
 "roman_numerals": {"n": "2026"}, "factorial_calculator": {"n": "10"}, "fibonacci": {"n": "10"}, "prime_checker": {"n": "97"},
 "random_number": {"min": "1", "max": "100"}, "quadratic_solver": {"a": "1", "b": "-3", "c": "2"},
 "proportion_calculator": {"a": "2", "b": "4", "c": "10"}, "caesar_cipher": {"text": "abc", "shift": "3"},
 "case_convert": {"text": "Hello World", "case": "snake"}, "truncate_text": {"text": "Hello wonderful world", "length": "10"},
 "fancy_text_generator": {"text": "Hello", "style": "bold"}, "http_headers_reference": {"header": "Content-Type"},
 "http_status": {"code": "404"}, "mime_lookup": {"ext": "pdf"}, "logarithm_calculator": {"x": "1000", "base": "10"},
 "exponent_calculator": {"base": "2", "exponent": "10"}, "mortgage_calculator": {"principal": "500000", "annual_rate": "4", "years": "20"},
 "emi_calculator": {"principal": "100000", "annual_rate": "6", "years": "5"}, "loan_calculator": {"principal": "100000", "annual_rate": "6", "years": "5"},
 "inflation_calculator": {"amount": "1000", "rate": "3", "years": "10"}, "conventional_commit": {"type": "feat", "summary": "add offline mode"},
 "git_branch_name": {"text": "Add offline mode"}, "hashtag_formatter": {"text": "summer sale"}, "dice_roller": {"dice": "2", "sides": "6"},
 "number_to_words": {"number": "1234"}, "amount_in_words": {"amount": "1500"}, "aspect_ratio_calculator": {"width": "1920", "height": "1080"},
 "viewport_calculator": {"width": "1920", "height": "1080"}, "px_to_rem": {"value": "24"}, "spacing_calculator": {"value": "16"},
 "grid_calculator": {"container": "1200", "columns": "12", "gap": "24"}, "dpi_calculator": {"width": "1920", "height": "1080", "diagonal_inches": "15.6"},
 "query_string_builder": {"items": "a=1\nb=two"}, "query_string_parser": {"query": "a=1&b=two"}, "random_picker": {"items": "a, b, c"},
 "jwt_generator": {"header": '{"alg":"HS256","typ":"JWT"}', "payload": '{"sub":"1"}', "secret": "s3cret"},
 "json_path": {"json": '{"a":{"b":1}}', "path": "$.a.b"}, "json_flatten": {"json": '{"a":{"b":1}}'}, "json_to_yaml": {"json": '{"a":1}'},
 "cidr_splitter": {"cidr": "10.0.0.0/24", "size": "26"}, "weighted_average": {"values": "80,90,70", "weights": "1,2,1"},
 "standard_deviation": {"numbers": "2,4,4,4,5,5,7,9"}, "percentile_calculator": {"numbers": "1,2,3,4,5,6,7,8,9,10", "percentile": "90"},
 "freelance_rate_calculator": {"target_annual": "200000"}, "savings_goal": {"target": "50000", "years": "3", "annual_rate": "4"},
 "revenue_calculator": {"units": "100", "price": "50"}, "responsive_font_calculator": {"min_size": "16", "max_size": "24", "min_width": "320", "max_width": "1280"},
 "luhn_check": {"number": "4539578763621486"}, "isbn_check": {"isbn": "9780306406157"}, "palindrome_check": {"text": "racecar"},
 "regex_escape": {"text": "a.b*c"}, "find_replace": {"text": "Hello World", "find": "World", "replace": "AGOS"},
 "trim_whitespace": {"text": "  hi  "}, "whitespace_visualizer": {"text": "a b\tc"}, "line_numbers": {"text": "a\nb"},
 "sort_lines": {"text": "b\na\nc"}, "reverse_lines": {"text": "a\nb"}, "shuffle_lines": {"text": "a\nb\nc", "seed": "1"},
 "remove_duplicate_lines": {"text": "a\na\nb"}, "remove_empty_lines": {"text": "a\n\nb"}, "repeated_phrase_finder": {"text": "the cat the cat the cat sat"},
 "duplicate_word_finder": {"text": "the the cat"}, "lorem_ipsum": {}, "random_name": {}, "uuid_generate": {},
 "text_redactor": {"text": "mail a@b.co phone +966501234567"},
}
def args_for(name, schema):
    if name in O:
        return O[name]
    props = schema.get("properties") or {}
    return {k: D[k] for k in (schema.get("required") or []) if k in D}


O.setdefault("ascii_converter", {"text": "Hi AGOS"})
