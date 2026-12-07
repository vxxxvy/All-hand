'''Batch-3 data tools: URL and HTTP helpers, SQL generation, JWT inspection, JSON paths, CSV/TSV, YAML<->JSON.

Pure local computation (stdlib only). URL parsing and JWT decoding never fetch anything; the HTTP status and
MIME tables are static reference data. JSON tools are strict (no NaN/Infinity, same rule as batch 2).
'''
from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import io
import json
import re
import unicodedata
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

from . import _common as K

_T = K.Table()
tool = _T.tool
NL = chr(10)
TAB = chr(9)
MAX_ROWS = 2000


# ------------------------------------------------------------------ URL tools
@tool('url_parser', 'تحليل URL: بروتوكول ومضيف ومنفذ ومسار واستعلام ومرساة والمستخدم وكلمة المرور. لا يتصل بالشبكة. الحقول: url.',
      req={'url': 2000})
def url_parser(args):
    p = urlparse(K.need(args, 'url', limit=2000))
    if not p.scheme or not p.netloc and not p.path:
        raise ValueError('URL غير صالح.')
    rows = [('البروتوكول', p.scheme), ('المضيف', p.hostname or ''), ('المنفذ', str(p.port) if p.port else ''),
            ('المستخدم', p.username or ''), ('كلمة المرور', p.password or ''),
            ('المسار', p.path), ('الاستعلام', p.query), ('المرساة', p.fragment)]
    return NL.join(f'{a}: {b}' for a, b in rows if b != '')


@tool('query_string_builder', 'بناء سلسلة استعلام من مفاتيح وقيم مع ترميز URL (تُحذف القيم الفارغة إلا إن أردتها). الحقول: items (كل سطر key=value)، encode (yes|no).',
      req={'items': 5000}, opt={'encode': 5})
def query_string_builder(args):
    pairs, enc = [], K.flag(args, 'encode', True)
    for raw in K.need(args, 'items', limit=5000).splitlines():
        line = raw.strip()
        if not line:
            continue
        if '=' not in line:
            raise ValueError('كل سطر يجب أن يكون key=value: ' + raw[:40])
        k, v = line.split('=', 1)
        k, v = k.strip(), v.strip()
        if not k:
            raise ValueError('المفتاح فارغ: ' + raw[:40])
        pairs.append((k, v) if not enc else (quote(k), quote(v)))
    if not pairs:
        raise ValueError('لا توجد عناصر.')
    return '&'.join(f'{k}={v}' for k, v in pairs)


@tool('query_string_parser', 'تحليل سلسلة استعلام إلى كل زوج key=value في سطر (يُفك ترميز URL ويكرر المفاتيح المكررة). الحقول: query.',
      req={'query': 5000})
def query_string_parser(args):
    pairs = parse_qsl(K.need(args, 'query', limit=5000), keep_blank_values=True)
    return NL.join(f'{k}: {v}' for k, v in pairs) if pairs else 'لا أزواج.'


@tool('url_encoder', 'ترميز URL كامل للنص (يتضمن / و:). الحقول: text.', req={'text': 20000})
def url_encoder(args):
    return quote(K.need(args, 'text'), safe='')


@tool('url_decoder', 'فك ترميز URL للنص. الحقول: text.', req={'text': 20000})
def url_decoder(args):
    return unquote(K.need(args, 'text'))


@tool('url_cleaner', 'تنظيف URL: إزالة وسوم UTM وفرز المفاتيح مع الحفاظ على البروتوكول والأحرف الكبيرة للمضيف. الحقول: url, keep_utm (yes|no).',
      req={'url': 2000}, opt={'keep_utm': 5})
def url_cleaner(args):
    p = urlparse(K.need(args, 'url', limit=2000))
    if not p.scheme or not p.netloc:
        raise ValueError('URL غير صالح (يحتاج بروتوكولًا ومضيفًا).')
    keep = K.flag(args, 'keep_utm')
    pairs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if keep or k.lower() not in ('utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'utm_id')]
    pairs.sort(key=lambda kv: kv[0].lower())
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(pairs), p.fragment))


_UTM_KEYS = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'utm_id')


@tool('utm_builder', 'بناء URL بوسوم UTM (يُنشأ من رابط الحالي أو من رابط نظيف + العنوان والوسيط والحملة واختياري الكلمة والمحتوى والمعرف). الحقول: url, source, medium, campaign, term, content, id.',
      req={'url': 2000, 'source': 100, 'medium': 100, 'campaign': 100}, opt={'term': 200, 'content': 200, 'id': 200})
def utm_builder(args):
    base = K.need(args, 'url', limit=2000).strip()
    p = urlparse(base)
    if not p.scheme or not p.netloc:
        raise ValueError('URL غير صالح (يحتاج بروتوكولًا ومضيفًا).')
    existing = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                if k.lower() not in _UTM_KEYS]
    news = []
    for field, utm in (('source', 'utm_source'), ('medium', 'utm_medium'), ('campaign', 'utm_campaign'),
                       ('term', 'utm_term'), ('content', 'utm_content'), ('id', 'utm_id')):
        v = args.get(field)
        if v is not None and str(v).strip():
            news.append((utm, K.txt(v, field, 200).strip()))
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(existing + news), p.fragment))


@tool('utm_cleaner', 'إزالة كل وسوم UTM من URL وفرز بقية المفاتيح. الحقول: url.', req={'url': 2000})
def utm_cleaner(args):
    return _T.impl['url_cleaner']({'url': K.need(args, 'url', limit=2000), 'keep_utm': 'no'})


@tool('github_url_parser', 'تحليل رابط GitHub أو GitLab: المضيف والمستخدم والريبو (واستخراج .git عند الحاجة). لا يتصل بالشبكة. الحقول: url.',
      req={'url': 2000})
def github_url_parser(args):
    s = K.need(args, 'url', limit=2000).strip()
    m = re.fullmatch(r'(?:https?://)?(github|gitlab)\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:[.]git)?/?', s, re.IGNORECASE)
    if not m:
        raise ValueError('رابط GitHub/GitLab غير صالح.')
    host, user, repo = m.group(1).lower(), m.group(2), m.group(3)
    if not repo:
        raise ValueError('الريبو مطلوب.')
    return f'المضيف: {host}.com' + NL + f'المستخدم/المنظمة: {user}' + NL + f'الريبو: {repo}' + NL + f'الرابط: https://{host}.com/{user}/{repo}'


# ------------------------------------------------------------------ HTTP reference
_STATUS = {100: 'Continue', 101: 'Switching Protocols', 200: 'OK', 201: 'Created', 202: 'Accepted',
           204: 'No Content', 206: 'Partial Content', 301: 'Moved Permanently', 302: 'Found', 304: 'Not Modified',
           307: 'Temporary Redirect', 308: 'Permanent Redirect', 400: 'Bad Request', 401: 'Unauthorized',
           403: 'Forbidden', 404: 'Not Found', 405: 'Method Not Allowed', 408: 'Request Timeout',
           409: 'Conflict', 410: 'Gone', 413: 'Payload Too Large', 415: 'Unsupported Media Type',
           422: 'Unprocessable Entity', 429: 'Too Many Requests', 500: 'Internal Server Error',
           501: 'Not Implemented', 502: 'Bad Gateway', 503: 'Service Unavailable', 504: 'Gateway Timeout'}


@tool('http_status', 'بطاقة مرجعية لرمز حالة HTTP: الرقم والاسم والمعنى الدلالي. بيانات ثابتة لا اتصال بالشبكة. الحقول: code.',
      req={'code': 5})
def http_status(args):
    code = K.integer(args, 'code', 100, 599)
    if code not in _STATUS:
        raise ValueError('رمز HTTP غير معروف في المرجع.')
    name = _STATUS[code]
    fam = f'{code // 100}00'
    meaning = {'1': 'معلوماتي: الطلب قيد المعالجة', '2': 'نجاح: الطلب فهم ونفذ', '3': 'إعادة توجيه',
               '4': 'خطأ من العميل', '5': 'خطأ من الخادم'}[str(code)[0]]
    return f'{code} {name}' + NL + meaning + NL + f'العائلة: {fam}'


_MIME = {'html': 'text/html', 'htm': 'text/html', 'css': 'text/css', 'js': 'text/javascript',
         'json': 'application/json', 'xml': 'application/xml', 'txt': 'text/plain', 'md': 'text/markdown',
         'csv': 'text/csv', 'tsv': 'text/tab-separated-values', 'pdf': 'application/pdf', 'zip': 'application/zip',
         'gz': 'application/gzip', 'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif',
         'webp': 'image/webp', 'svg': 'image/svg+xml', 'ico': 'image/x-icon', 'bmp': 'image/bmp',
         'avif': 'image/avif', 'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'ogg': 'audio/ogg', 'mp4': 'video/mp4',
         'webm': 'video/webm', 'mov': 'video/quicktime', 'woff': 'font/woff', 'woff2': 'font/woff2',
         'ttf': 'font/ttf', 'otf': 'font/otf', 'wasm': 'application/wasm', 'apk': 'application/vnd.android.package-archive',
         'epub': 'application/epub+zip', 'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
         'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
         'sql': 'application/sql', 'yaml': 'application/yaml', 'yml': 'application/yaml', 'toml': 'application/toml'}


@tool('mime_lookup', 'نوع MIME لامتداد ملف من جدول ثابت. الحقول: ext (مع أو بلا نقطة).', req={'ext': 20})
def mime_lookup(args):
    ext = K.need(args, 'ext', limit=20).strip().lower().lstrip('.')
    if not ext or not re.fullmatch(r'[a-z0-9+.-]+', ext):
        raise ValueError('امتداد غير صالح.')
    return _MIME.get(ext) or 'application/octet-stream'


@tool('http_headers_reference', 'بطاقة مرجعية لرأس HTTP شائع: المعنى والاستخدام. الحقول: header (الاسم أو كلمة دالة مثل cache أو auth).',
      req={'header': 60})
def http_headers_reference(args):
    h = K.need(args, 'header', limit=60).strip().lower()
    if h in ('auth', 'authorization'):
        return 'Authorization: يُرسل مع الطلب ليثبت الهوية، غالبًا Bearer <token> (JWT) أو Basic base64(user:pass). لا تُرسل الأسرار مع GET أو لجهات غير موثوقة.'
    if h in ('cache', 'cache-control'):
        return 'Cache-Control: يضبط التخزين المؤقت. الشائع: no-cache (تحقق قبل الاستخدام)، no-store (لا تخزن أبدًا)، max-age=<ثوانٍ>.'
    if h in ('content-type',):
        return 'Content-Type: يصف نوع جسم الطلب/الاستجابة، مثل application/json أو multipart/form-data، غالبًا مع charset=utf-8.'
    if h in ('accept',):
        return 'Accept: ما يفضله العميل من الأنواع في الرد، مثل application/json أو text/html.'
    if h in ('cors', 'access-control'):
        return 'CORS: Access-Control-Allow-Origin يحدد أي أصل يمكنه قراءة الاستجابة من المتصفح؛ القيمة * مفتوحة لكل الأصول.'
    if h in ('cookie', 'set-cookie'):
        return 'Cookie/Set-Cookie: الحالة بين الطلبات؛ Set-Cookie من الخادم وCookie من العميل. قد تحمل هوية جلسة، فلا تُرسل عبر http://.'
    if h in ('user-agent',):
        return 'User-Agent: يصف العميل (المتصفح/التطبيق) للخادم. قيمته يُسهل تزويرها، فلا يُعتمد عليها للتعريف.'
    if h in ('referer', 'referrer'):
        return 'Referer: الصفحة التي جاء منها الزائر. يكشف أحيانًا معلومات، ويمكن ضبطه أو حذفه حسب السياسة.'
    if h in ('x-frame-options', 'csp', 'content-security-policy'):
        return 'X-Frame-Options/CSP: يحددان ما يمكن تضمينه في الصفحة (منع clickjacking) ومصادر السكربت المسموحة.'
    if h in ('etag', 'if-none-match', 'last-modified', 'if-modified-since'):
        return 'التخزين المؤقت الشرطي: ETag/Last-Modified يميزان النسخة؛ If-None-Match/If-Modified-Since يسمحان برد 304 إذا لم تتغير.'
    if h in ('server', 'x-powered-by'):
        return 'Server/X-Powered-By: يكشفان تقنية الخادم، ويوصى بإخفائهما من باب تقليل معلومات الهجوم.'
    if h in ('hsts', 'strict-transport-security'):
        return 'Strict-Transport-Security: يفرض على المتصفح استخدام HTTPS فقط لهذا المضيف لمدة max-age ثانية.'
    raise ValueError('الرأس غير معروف في المرجع. جرّب: authorization, cache-control, content-type, accept, cors, cookie, user-agent, referer, csp, etag, hsts.')


# ------------------------------------------------------------------ SQL helpers (generate text only, never run)
_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*$')
_IDENTS = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:[.][A-Za-z_][A-Za-z0-9_]*)?')


def _idents(s, what='المعرّفات'):
    bad = [x for x in s.split(',') if x.strip() and not _IDENT.fullmatch(x.strip())]
    if bad:
        raise ValueError(f'{what}: معرّف غير صالح: {bad[0][:40]}')
    return [x.strip() for x in s.split(',') if x.strip()]


def _sql_literal(v, pos):
    s = str(v)
    if s == '' and pos:
        return 'NULL'
    return chr(39) + s.replace(chr(39), chr(39) + chr(39)) + chr(39)


def _sql_rows(text, cols):
    lines = [x for x in text.replace('\r\n', '\n').split('\n') if x.strip()]
    if not lines:
        raise ValueError('لا توجد صفوف.')
    out = []
    for i, line in enumerate(lines[:MAX_ROWS], 1):
        row = line.split('\t')
        if len(row) == 1:
            row = line.split(',')
        if len(row) != len(cols):
            raise ValueError(f'السطر {i}: توقع {len(cols)} قيمة ووجد {len(row)}.')
        out.append(row)
    return out


@tool('sql_insert_generator', 'توليد جمل INSERT جاهزة (لا ينفّذ SQL أبدًا): كل صف مقطع TSV أو CSV بفاصلة، قيم مفصولة بتبويب أو فاصلة. الحقول: table, columns (مفصولة بفاصلة), rows (كل سطر صف), batch (عدد الصفوف لكل جملة، الافتراضي 100).',
      req={'table': 100, 'columns': 500, 'rows': 20000}, opt={'batch': 5})
def sql_insert_generator(args):
    table = K.need(args, 'table', limit=100).strip()
    if not _IDENT.fullmatch(table):
        raise ValueError('اسم الجدول غير صالح.')
    cols = _idents(K.need(args, 'columns', limit=500))
    rows = _sql_rows(K.need(args, 'rows', limit=20000), cols)
    batch = K.integer(args, 'batch', 1, 1000, 100)
    head = 'INSERT INTO ' + table + ' (' + ', '.join(cols) + ') VALUES '
    out, cur = [], []
    for i, row in enumerate(rows, 1):
        cur.append('(' + ', '.join(_sql_literal(v, True) for v in row) + ')')
        if i % batch == 0:
            out.append(head + ', '.join(cur) + ';')
            cur = []
    if cur:
        out.append(head + ', '.join(cur) + ';')
    return NL.join(out)


@tool('sql_in_clause', 'توليد قسم IN(...) آمن (قيم نصية مقتبسة بتهريب الفاصلة العليا) من قائمة مفصولة بفواصل أو أسطر. لا ينفّذ SQL. الحقول: values.',
      req={'values': 20000})
def sql_in_clause(args):
    text = K.need(args, 'values', limit=20000).replace('\r\n', '\n')
    vals = [x.strip() for x in re.split(r'[,\n\u060c]', text) if x.strip()]
    if not vals:
        raise ValueError('لا توجد قيم.')
    if len(vals) > 2000:
        raise ValueError('كثير جدًا (الحد 2000 قيمة).')
    return 'IN (' + ', '.join(_sql_literal(v, False) for v in vals) + ')'


@tool('sql_formatter', 'تنسيق جملة SQL: رفع الكلمات المفتاحية ومسافات بسيطة (مُصمم للقراءة لا للتحليل الكامل). الحقول: text, keywords_case (upper|lower).',
      req={'text': 20000}, opt={'keywords_case': 10})
def sql_formatter(args):
    s = K.need(args, 'text', limit=20000)
    words = [w for w in re.split(r'(\s+)|([(),.;])', s) if w]
    kw = {'SELECT', 'FROM', 'WHERE', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE', 'CREATE', 'TABLE',
          'INDEX', 'JOIN', 'LEFT', 'RIGHT', 'INNER', 'OUTER', 'FULL', 'ON', 'AND', 'OR', 'NOT', 'NULL', 'ORDER',
          'BY', 'GROUP', 'HAVING', 'LIMIT', 'OFFSET', 'AS', 'DISTINCT', 'UNION', 'ALL', 'WHEN', 'THEN', 'ELSE',
          'END', 'CASE', 'IF', 'RETURNING'}
    lower = K.pick(args, 'keywords_case', ('upper', 'lower'), 'upper') == 'lower'
    out = []
    for w in words:
        if w.isspace():
            out.append(' ' if NL not in w else NL)
        elif re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', w) and w.upper() in kw:
            out.append(w.lower() if lower else w.upper())
        else:
            out.append(w)
    return ''.join(out)


@tool('sql_minifier', 'تصغير SQL: حذف التعليقات والمسافات الزائدة مع ترك السلاسل (ضمن اقتباس مفرد) سليمة. الحقول: text.', req={'text': 20000})
def sql_minifier(args):
    s = K.need(args, 'text', limit=20000)
    out, i, n, in_str, had = [], 0, len(s), False, False
    while i < n:
        c = s[i]
        if in_str:
            out.append(c)
            if c == chr(39):
                if i + 1 < n and s[i + 1] == chr(39):
                    out.append(chr(39))
                    i += 1
                else:
                    in_str = False
            i += 1
            continue
        if c == chr(39):
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == '-' and s[i:i + 2] == '--':
            j = s.find('\n', i)
            i = n if j < 0 else j + 1
            continue
        if c == '/' and s[i:i + 2] == '/*':
            j = s.find('*/', i + 2)
            i = n if j < 0 else j + 2
            continue
        if c.isspace():
            had = bool(out) and not out[-1].isspace()
            if had:
                out.append(' ')
            i += 1
            continue
        out.append(c)
        i += 1
    return ''.join(out).strip()


# ------------------------------------------------------------------ JWT (decode/inspect only, verify nothing)
def _b64url(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


@tool('jwt_decoder', 'فك JWT إلى الأجزاء الثلاثة: الترويسة والحمولة والتوقيع (base64url بلا تحقق من التوقيع؛ التوقيع يُعرض نصًا ترميزيًا فقط). الحقول: token.',
      req={'token': 20000})
def jwt_decoder(args):
    parts = K.need(args, 'token', limit=20000).strip().split('.')
    if len(parts) != 3:
        raise ValueError('JWT يجب أن يكون ثلاثة أجزاء مفصولة بنقاط.')
    try:
        head = K.strict_loads(_b64url(parts[0]).decode('utf-8'))
        body = K.strict_loads(_b64url(parts[1]).decode('utf-8'))
    except (ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError) as e:
        raise ValueError('JWT غير صالح: ' + str(e)[:60])
    return 'الترويسة: ' + json.dumps(head, ensure_ascii=False) + NL + NL + 'الحمولة: ' + json.dumps(body, ensure_ascii=False) + NL + NL + 'التوقيع: ' + parts[2][:60] + ('...' if len(parts[2]) > 60 else '')


@tool('jwt_inspect', 'فحص JWT: خوارزمية الترويسة والمواعيد (exp, nbf, iat) وحالة كل منها والمرسل والجمهور والإصدار إن وردت. تحقق بصري فقط لا تحقق توقيع. الحقول: token.',
      req={'token': 20000})
def jwt_inspect(args):
    parts = K.need(args, 'token', limit=20000).strip().split('.')
    if len(parts) != 3:
        raise ValueError('JWT يجب أن يكون ثلاثة أجزاء.')
    try:
        head = K.strict_loads(_b64url(parts[0]).decode('utf-8'))
        body = K.strict_loads(_b64url(parts[1]).decode('utf-8'))
    except (ValueError, UnicodeDecodeError, binascii.Error, json.JSONDecodeError) as e:
        raise ValueError('JWT غير صالح: ' + str(e)[:60])
    rows = ['الخوارزمية: ' + str(head.get('alg', '(غير محدد)')), 'النوع: ' + str(head.get('typ', ''))]
    import time as _time
    now = _time.time()
    for key, what in (('exp', 'الانتهاء'), ('nbf', 'البداية'), ('iat', 'الإصدار')):
        v = body.get(key)
        if v is None:
            continue
        rows.append(f'{what} ({key}): {v} — ' + ('لم يصل بعد' if key == 'nbf' and now < v else ('انتهى' if key == 'exp' and now >= v else 'ساري')))
    for key, what in (('iss', 'المرسل'), ('sub', 'الموضوع'), ('aud', 'الجمهور')):
        if body.get(key) is not None:
            rows.append(f'{what} ({key}): {json.dumps(body[key], ensure_ascii=False)}')
    return NL.join(rows)


@tool('jwt_generator', 'توليد JWT بترويسة وحمولة JSON مع توقيع HMAC-SHA256 (HS256) بقيمة secret المعطاة. للتجريب والاختبار فقط، ولا يصلح إنتاجًا بدون إدارة مفاتيح. الحقول: header, payload, secret.',
      req={'header': 5000, 'payload': 20000, 'secret': 2000})
def jwt_generator(args):
    head = K.strict_loads(K.need(args, 'header', limit=5000))
    body = K.strict_loads(K.need(args, 'payload', limit=20000))
    if not isinstance(head, dict) or not isinstance(body, dict):
        raise ValueError('الترويسة والحمولة يجب أن تكونا كائنات JSON.')
    secret = K.txt(args.get('secret'), 'secret', 2000)
    def enc(x):
        return base64.urlsafe_b64encode(json.dumps(x, separators=(',', ':')).encode('utf-8')).rstrip(b'=').decode('ascii')
    h, p = enc(head), enc(body)
    sig = base64.urlsafe_b64encode(hashlib.sha256((h + '.' + p + secret).encode('utf-8')).digest()).rstrip(b'=').decode('ascii')
    return h + '.' + p + '.' + sig


# ------------------------------------------------------------------ JSON tools (strict: no NaN/Infinity)
@tool('json_validator', 'فحص صحة JSON بدقة (يرفض NaN وInfinity والأعداد التي تفيض إلى ما لا نهاية) مع موقع الخطأ. الحقول: text.',
      req={'text': 20000})
def json_validator(args):
    s = K.need(args, 'text')
    try:
        v = K.strict_loads(s)
    except ValueError as e:
        return 'خطأ: JSON غير صالح: ' + str(e)[:120]
    return 'JSON صالح. النوع: ' + ('كائن' if isinstance(v, dict) else 'مصفوفة' if isinstance(v, list) else 'قيمة ' + type(v).__name__)


@tool('json_escape', 'ترميز JSON: تحويل نص إلى سلسلة JSON مقتبسة مع تهريب المحارف. الحقول: text.', req={'text': 20000})
def json_escape(args):
    return json.dumps(K.need(args, 'text'), ensure_ascii=False)


@tool('json_unescape', 'فك ترميز سلسلة JSON (مثل "a\nb" إلى نص). الحقول: text.', req={'text': 20000})
def json_unescape(args):
    s = K.need(args, 'text')
    try:
        v = json.loads(s)
    except ValueError as e:
        raise ValueError('JSON غير صالح: ' + str(e)[:80])
    if not isinstance(v, str):
        raise ValueError('المدخل يجب أن يكون سلسلة JSON مقتبسة.')
    return v


def _unflatten(paths):
    root = None

    def parse_path(p):
        out = []
        i, n = 0, len(p)
        while i < n:
            c = p[i]
            if c == '[':
                j = p.find(']', i)
                if j < 0 or not p[i + 1:j].strip().isdigit():
                    raise ValueError('مسار غير صالح: ' + p[:60])
                out.append(('idx', int(p[i + 1:j].strip())))
                i = j + 1
                continue
            if c == chr(92):
                if i + 1 >= n:
#@@CONTINUE@@
