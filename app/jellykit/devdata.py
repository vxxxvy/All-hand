'''Batch-3 data tools: URL and HTTP helpers, SQL generation, JWT inspection, JSON paths, CSV/TSV, YAML<->JSON.

Pure local computation (stdlib only). URL parsing and JWT decoding never fetch anything; the HTTP status and
MIME tables are static reference data. JSON tools are strict (no NaN/Infinity, same rule as batch 2).
'''
from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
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


def _clean_url(raw, keep):
    """Shared by url_cleaner and utm_cleaner: a plain helper, so one tool never calls another through the registry."""
    p = urlparse(raw)
    if not p.scheme or not p.netloc:
        raise ValueError('URL غير صالح (يحتاج بروتوكولًا ومضيفًا).')
    pairs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if keep or k.lower() not in _UTM_KEYS]
    pairs.sort(key=lambda kv: kv[0].lower())
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(pairs), p.fragment))


@tool('url_cleaner', 'تنظيف URL: إزالة وسوم UTM وفرز المفاتيح مع الحفاظ على البروتوكول والأحرف الكبيرة للمضيف. الحقول: url, keep_utm (yes|no).',
      req={'url': 2000}, opt={'keep_utm': 5})
def url_cleaner(args):
    return _clean_url(K.need(args, 'url', limit=2000), K.flag(args, 'keep_utm'))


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
    return _clean_url(K.need(args, 'url', limit=2000), False)


@tool('github_url_parser', 'تحليل رابط GitHub أو GitLab: المضيف والمستخدم والريبو (واستخراج .git عند الحاجة). لا يتصل بالشبكة. الحقول: url.',
      req={'url': 2000})
def github_url_parser(args):
    s = K.need(args, 'url', limit=2000).strip()
    s = s.split('#', 1)[0].split('?', 1)[0]
    m = re.fullmatch(r'(?:https?://)?(?:www\.)?(github|gitlab)\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:[.]git)?'
                     r'(?:/(?:-/)?(blob|tree|raw)/([^/]+)(/.*)?)?/?', s, re.IGNORECASE)
    if not m:
        raise ValueError('رابط GitHub/GitLab غير صالح.')
    host, user, repo = m.group(1).lower(), m.group(2), m.group(3)
    if not repo:
        raise ValueError('الريبو مطلوب.')
    out = f'المضيف: {host}.com' + NL + f'المستخدم/المنظمة: {user}' + NL + f'الريبو: {repo}' + NL + f'الرابط: https://{host}.com/{user}/{repo}'
    if m.group(4):
        out += NL + f'النوع: {m.group(4).lower()}' + NL + f'الفرع/المرجع: {m.group(5)}'
        if m.group(6) and m.group(6).strip('/'):
            out += NL + f'المسار: {m.group(6).strip("/")}'
    return out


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
    if head.get('alg') not in (None, 'HS256'):
        raise ValueError('jwt_generator يولّد HS256 فقط: اجعل alg في الترويسة HS256.')
    secret = K.txt(args.get('secret'), 'secret', 2000)
    def enc(x):
        return base64.urlsafe_b64encode(json.dumps(x, separators=(',', ':')).encode('utf-8')).rstrip(b'=').decode('ascii')
    h, p = enc(head), enc(body)
    signing_input = (h + '.' + p).encode('ascii')
    sig = base64.urlsafe_b64encode(hmac.new(secret.encode('utf-8'), signing_input, hashlib.sha256).digest()).rstrip(b'=').decode('ascii')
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
                    raise ValueError('مسار ينتهي بعلامة escape: ' + p[:60])
                out.append(p[i + 1])
                i += 2
                continue
            if c == '.':
                i += 1
                continue
            j = i
            while j < n and p[j] not in '[.' + chr(92):
                j += 1
            out.append(p[i:j])
            i = j
        if not out:
            raise ValueError('مسار فارغ.')
        return out

    def build(segs, v):
        seg = segs[0]
        if len(segs) == 1:
            if isinstance(seg, tuple):
                lst = [None] * (seg[1] + 1)
                lst[seg[1]] = v
                return lst
            return {seg: v}
        rest = segs[1:]
        if isinstance(seg, tuple):
            lst = [None] * (seg[1] + 1)
            lst[seg[1]] = build(rest, v)
            return lst
        return {seg: build(rest, v)}

    def merge(a, b):
        if isinstance(b, dict):
            if a is None:
                return b
            if not isinstance(a, dict):
                raise ValueError('مسار متعارض مع قيمة موجودة.')
            for k, v in b.items():
                if k not in a:
                    a[k] = v
                elif isinstance(v, (dict, list)):
                    a[k] = merge(a[k], v)
                elif a[k] != v:
                    raise ValueError('مفتاح مكرر بقيمتين: ' + str(k)[:60])
            return a
        if isinstance(b, list):
            if a is None:
                return b
            if not isinstance(a, list):
                raise ValueError('مسار متعارض مع قيمة موجودة.')
            for i, v in enumerate(b):
                if v is None:
                    continue
                if i < len(a):
                    a[i] = merge(a[i], v)
                else:
                    a.extend([None] * (i - len(a)))
                    a.append(v)
            return a
        return b

    for p, v in paths:
        root = merge(root, build(parse_path(p), v))
    return root

def _deep_get(node, parts):
    cur = node
    for p in parts:
        if isinstance(cur, dict) and isinstance(p, str) and p in cur:
            cur = cur[p]
        elif isinstance(cur, list) and isinstance(p, int) and 0 <= p < len(cur):
            cur = cur[p]
        else:
            raise ValueError('المسار غير موجود.')
    return cur


def _json_path_tokens(path):
    toks = []
    i, n = 0, len(path)
    while i < n:
        c = path[i]
        if c == '.' and toks and i + 1 < n and path[i + 1] not in '[]':
            i += 1
            continue
        if c == '[':
            j = path.find(']', i)
            if j < 0:
                raise ValueError('قوس غير مغلق في المسار.')
            inner = path[i + 1:j].strip()
            if re.fullmatch(r'[0-9]+', inner):
                toks.append(int(inner))
            elif re.fullmatch(r'["\'][^"\']*["\']', inner):
                toks.append(inner[1:-1])
            else:
                raise ValueError('فهرس غير صالح: ' + inner[:20])
            i = j + 1
        else:
            j = i
            while j < n and path[j] not in '[.':
                j += 1
            seg = path[i:j]
            if not seg:
                raise ValueError('مسار غير صالح.')
            toks.append(seg)
            i = j
    return toks


@tool('json_path', 'قراءة قيمة من JSON عبر مسار يشبه jq: a.b.c أو a[0]["x"] (الفهرس داخل القوس فقط؛ بلا نجوم). الحقول: json, path.',
      req={'json': 20000, 'path': 2000})
def json_path(args):
    doc = K.strict_loads(K.need(args, 'json'))
    path = K.need(args, 'path', limit=2000).strip()
    if path.startswith('$'):  # JSONPath root: $.a.b / $['a'] / $[0]
        path = path[1:].lstrip('.')
    try:
        v = _deep_get(doc, _json_path_tokens(path))
    except (ValueError, KeyError, IndexError) as e:
        raise ValueError(str(e)[:80])
    return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)


@tool('json_flatten', 'تسطيح JSON إلى مفاتيح منقطة (النقاط في الأسماء تُهرب بـ[نقطة] مهربة والمصفوفات بفهرس [n]). الحقول: json, separator (الافتراضي .).',
      req={'json': 20000}, opt={'separator': 8})
def json_flatten(args):
    doc = K.strict_loads(K.need(args, 'json'))
    sep = K.opt(args, 'separator', '.', 8)
    if sep in ('', '\\', '['):
        raise ValueError('separator غير صالح.')
    out = {}

    def walk(node, prefix):
        if isinstance(node, dict):
            for k, v in node.items():
                kk = str(k).replace(sep, chr(92) + sep).replace('[', chr(92) + '[')
                walk(v, prefix + sep + kk if prefix else kk)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, prefix + '[' + str(i) + ']')
        else:
            out[prefix] = node
    walk(doc, '')
    return NL.join(prefix + ': ' + json.dumps(v, ensure_ascii=False) for prefix, v in out.items())


@tool('json_unflatten', 'إعادة بناء JSON من مفاتيح منقطة (كل سطر key: value). الحقول: text.', req={'text': 20000})
def json_unflatten(args):
    paths = []
    for line in K.need(args, 'text').splitlines():
        line = line.strip()
        if not line:
            continue
        if ': ' not in line:
            raise ValueError('كل سطر يجب أن يكون key: value: ' + line[:60])
        k, v = line.split(': ', 1)
        paths.append((k.strip(), K.strict_loads(v)))
    if not paths:
        raise ValueError('لا توجد أسطر.')
    return json.dumps(_unflatten(paths), ensure_ascii=False, indent=2)


@tool('json_diff', 'مقارنة كائنين JSON وإظهار التغييرات كقائمة مسارات. الحقول: a, b.', req={'a': 20000, 'b': 20000})
def json_diff(args):
    a = K.strict_loads(K.need(args, 'a'))
    b = K.strict_loads(K.need(args, 'b'))
    out = []

    def diff(x, y, path):
        if type(x) is not type(y):
            out.append('غير النوع: ' + path + ' من ' + type(x).__name__ + ' إلى ' + type(y).__name__)
        elif isinstance(x, dict):
            for k in sorted(set(x) | set(y)):
                p = path + '.' + str(k) if path else str(k)
                if k not in x:
                    out.append('أضيف: ' + p + ' = ' + json.dumps(y[k], ensure_ascii=False))
                elif k not in y:
                    out.append('حذف: ' + p + ' = ' + json.dumps(x[k], ensure_ascii=False))
                else:
                    diff(x[k], y[k], p)
        elif isinstance(x, list):
            for i in range(max(len(x), len(y))):
                p = path + '[' + str(i) + ']'
                if i >= len(x):
                    out.append('أضيف: ' + p + ' = ' + json.dumps(y[i], ensure_ascii=False))
                elif i >= len(y):
                    out.append('حذف: ' + p + ' = ' + json.dumps(x[i], ensure_ascii=False))
                else:
                    diff(x[i], y[i], p)
        elif x != y:
            out.append('غيّر: ' + path + ' من ' + json.dumps(x, ensure_ascii=False) + ' إلى ' + json.dumps(y, ensure_ascii=False))
    diff(a, b, '')
    return NL.join(out) if out else 'البيانات متطابقة.'


@tool('json_sort_keys', 'ترتيب مفاتيح JSON داخل كل كائن (المصفوفات تبقى بترتيبها). الحقول: text, indent (0-8، الافتراضي 2).',
      req={'text': 20000}, opt={'indent': 2})
def json_sort_keys(args):
    doc = K.strict_loads(K.need(args, 'text'))
    indent = K.integer(args, 'indent', 0, 8, 2)
    return json.dumps(doc, ensure_ascii=False, indent=indent or None, sort_keys=True, separators=None if indent else (',', ':'))


@tool('json_minifier', 'تصغير JSON (بدون مسافات). يرفض NaN وInfinity. الحقول: text.', req={'text': 20000})
def json_minifier(args):
    return json.dumps(K.strict_loads(K.need(args, 'text')), separators=(',', ':'), ensure_ascii=False)


@tool('json_formatter', 'تنسيق JSON بمسافات. يرفض NaN وInfinity. الحقول: text, indent (0-8، الافتراضي 2).', req={'text': 20000}, opt={'indent': 2})
def json_formatter(args):
    doc = K.strict_loads(K.need(args, 'text'))
    indent = K.integer(args, 'indent', 0, 8, 2)
    return json.dumps(doc, ensure_ascii=False, indent=indent or None, separators=None if indent else (',', ':'))


def _nested_cell(v, minify: bool) -> str:
    """A nested object or array in one CSV/TSV cell: compact JSON by default, or with the usual spacing when
    minify=no (the option both converters document; it used to be read and then ignored)."""
    return json.dumps(v, separators=(',', ':') if minify else (', ', ': '), ensure_ascii=False)


@tool('json_to_csv', 'تحويل JSON (مصفوفة كائنات أو كائن) إلى CSV: المفاتيح صفوف العناوين بأول ظهور، والخلايا نصية، والخلايا المتداخلة JSON مضغوط. الحقول: json, delimiter (افتراضي فاصلة), minify (yes|no).',
      req={'json': 20000}, opt={'delimiter': 8, 'minify': 5})
def json_to_csv(args):
    doc = K.strict_loads(K.need(args, 'json'))
    delim = _delim(args, 'delimiter', ',')
    minify = K.flag(args, 'minify', True)
    rows = doc if isinstance(doc, list) else [doc]
    if not rows:
        raise ValueError('لا صفوف.')
    cols = []
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError('كل صف يجب أن يكون كائنًا.')
        for k in r:
            if k not in cols:
                cols.append(k)
    out = io.StringIO()
    w = csv.writer(out, delimiter=delim, lineterminator=NL)
    w.writerow(cols)
    for r in rows:
        cells = []
        for c in cols:
            v = r.get(c)
            cells.append(_nested_cell(v, minify) if isinstance(v, (dict, list)) else ('' if v is None else str(v)))
        w.writerow(cells)
    return out.getvalue()


@tool('csv_to_json', 'تحويل CSV إلى JSON (صفوف كائنات؛ الأرقام العددية تُكشف). الحقول: text, delimiter (افتراضي فاصلة), header (yes|no).',
      req={'text': 20000}, opt={'delimiter': 8, 'header': 5})
def csv_to_json(args):
    text = K.need(args, 'text')
    delim = _delim(args, 'delimiter', ',')
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except csv.Error as e:
        raise ValueError('CSV غير صالح: ' + str(e)[:80])
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise ValueError('لا صفوف.')
    has_header = K.flag(args, 'header', True)
    cols = rows[0] if has_header else ['c' + str(i + 1) for i in range(len(rows[0]))]
    body = rows[1:] if has_header else rows
    out = []
    for r in body:
        if len(r) > len(cols):
            raise ValueError('صف أطول من رأس الأعمدة.')
        obj = {}
        for i, c in enumerate(cols):
            v = r[i].strip() if i < len(r) else ''
            obj[c] = v
        out.append(obj)
    return json.dumps(out, ensure_ascii=False, indent=2)


@tool('json_to_tsv', 'تحويل JSON إلى TSV: المفاتيح أعمدة بأول ظهور والخلايا نصية والمتداخلة JSON مضغوط. الحقول: json, minify (yes|no).',
      req={'json': 20000}, opt={'minify': 5})
def json_to_tsv(args):
    doc = K.strict_loads(K.need(args, 'json'))
    minify = K.flag(args, 'minify', True)
    rows = doc if isinstance(doc, list) else [doc]
    if not rows:
        raise ValueError('لا صفوف.')
    cols = []
    for r in rows:
        if not isinstance(r, dict):
            raise ValueError('كل صف يجب أن يكون كائنًا.')
        for k in r:
            if k not in cols:
                cols.append(k)
    out = [TAB.join(str(c).replace(TAB, ' ') for c in cols)]  # header row, like json_to_csv
    for r in rows:
        cells = []
        for c in cols:
            v = r.get(c)
            cells.append(_nested_cell(v, minify).replace(TAB, ' ') if isinstance(v, (dict, list)) else ('' if v is None else str(v).replace(TAB, ' ')))
        out.append(TAB.join(cells))
    return NL.join(out)


# ------------------------------------------------------------------ CSV/TSV utilities
def _no_final_nl(text):
    """One trailing line terminator is dropped (the documented results have none); a newline inside a quoted
    field is data and stays."""
    return text[:-1] if text.endswith(NL) else text


def _delim(args, key, default):
    """A csv delimiter from user input: exactly one character, never the quote or a line break."""
    d = K.opt(args, key, default, 8)
    if len(d) != 1 or d in ('"', NL, '\r'):
        raise ValueError(key + ': يجب أن يكون محرفًا واحدًا غير علامة الاقتباس أو سطر جديد.')
    return d


@tool('csv_formatter', 'تنسيق CSV بصفوف متساوية العرض مع محاذاة حسب عرض الحروف الفعلي. الحقول: text, delimiter (افتراضي فاصلة), output_delimiter (افتراضي الفاصل نفسه), pad (من 0 إلى 8، الافتراضي 1).',
      req={'text': 20000}, opt={'delimiter': 8, 'output_delimiter': 8, 'pad': 2})
def csv_formatter(args):
    text = K.need(args, 'text')
    delim = _delim(args, 'delimiter', ',')
    out_delim = _delim(args, 'output_delimiter', delim)
    pad = K.integer(args, 'pad', 0, 8, 1)
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except csv.Error as e:
        raise ValueError('CSV غير صالح: ' + str(e)[:80])
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise ValueError('لا صفوف.')

    def width(s):
        return sum(1 if unicodedata.east_asian_width(c) in ('W', 'F') else 0.5 for c in s)
    widths = [max(width(c) for r in rows for c in [r[i] if i < len(r) else '']) for i in range(max(len(r) for r in rows))]
    return _fmt_csv(rows, widths, out_delim, pad)


def _fmt_csv(rows, widths, delim, pad):
    out = []
    for r in rows:
        cells = []
        for i, c in enumerate(r + [''] * (len(widths) - len(r))):
            if delim in c or '"' in c or NL in c:
                cells.append('"' + c.replace('"', '""') + '"')
            else:
                cells.append(c.ljust(int(widths[i] + pad)))
        out.append(delim.join(cells))
    return NL.join(out)


@tool('csv_delimiter_converter', 'تحويل فاصل CSV إلى فاصل آخر مع الاحترام للاقتباس. الحقول: text, from (افتراضي فاصلة), to (افتراضي تبويب).',
      req={'text': 20000}, opt={'from': 8, 'to': 8})
def csv_delimiter_converter(args):
    f, t = _delim(args, 'from', ','), _delim(args, 'to', TAB)
    if f == t:
        raise ValueError('from و to متساويان.')
    try:
        rows = list(csv.reader(io.StringIO(K.need(args, 'text')), delimiter=f))
    except csv.Error as e:
        raise ValueError('CSV غير صالح: ' + str(e)[:80])
    out = io.StringIO()
    w = csv.writer(out, delimiter=t, lineterminator=NL)
    for r in rows:
        w.writerow(r)
    return _no_final_nl(out.getvalue())


@tool('tsv_to_csv', 'تحويل TSV إلى CSV مع الاقتباس عند الحاجة. الحقول: text, delimiter (افتراضي فاصلة).', req={'text': 20000}, opt={'delimiter': 8})
def tsv_to_csv(args):
    text = K.need(args, 'text')
    delim = _delim(args, 'delimiter', ',')
    out = io.StringIO()
    w = csv.writer(out, delimiter=delim, lineterminator=NL)
    for row in csv.reader(io.StringIO(text), delimiter=TAB):
        w.writerow(row)
    return out.getvalue()


@tool('csv_to_tsv', 'تحويل CSV إلى TSV مع الاحترام للاقتباس. الحقول: text.', req={'text': 20000})
def csv_to_tsv(args):
    out = io.StringIO()
    w = csv.writer(out, delimiter=TAB, lineterminator=NL)
    for row in csv.reader(io.StringIO(K.need(args, 'text'))):
        w.writerow(row)
    return out.getvalue()


@tool('csv_split_column', 'تقسيم عمود CSV إلى عمودين بفاصل (تحذف الفرع الأصلي). الحقول: text, column (رقم يبدأ من 1), separator (افتراضي فاصلة), csv_delimiter (افتراضي فاصلة).',
      req={'text': 20000, 'column': 4}, opt={'separator': 8, 'csv_delimiter': 8})
def csv_split_column(args):
    text = K.need(args, 'text')
    delim = _delim(args, 'csv_delimiter', ',')
    col = K.integer(args, 'column', 1, 500)
    sep_raw = args.get('separator')
    # '' splits into characters; a whitespace separator (' ', tab) is kept as given, not stripped to ''
    sep = ',' if sep_raw is None else ('' if str(sep_raw) == '' else
                                       (K.txt(sep_raw, 'separator', 8) if not str(sep_raw).strip()
                                        else K.txt(sep_raw, 'separator', 8).strip()))
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except csv.Error as e:
        raise ValueError('CSV غير صالح: ' + str(e)[:80])
    out = []
    for i, r in enumerate(rows, 1):
        if col > len(r):
            raise ValueError(f'السطر {i}: العمود {col} غير موجود (لديه {len(r)} أعمدة).')
        parts = list(r[col - 1]) if sep == '' else r[col - 1].split(sep)
        if len(parts) == 1:
            raise ValueError(f'السطر {i}: الفاصل غير موجود في العمود {col}.')
        out.append(r[:col - 1] + parts + r[col:])
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=delim, lineterminator=NL)
    for r in out:
        w.writerow(r)
    return _no_final_nl(buf.getvalue())


# ------------------------------------------------------------------ YAML <-> JSON (subset parser, no PyYAML dependency)
_Y_SCALAR = {'null': None, '~': None, 'true': True, 'True': True, 'TRUE': True, 'false': False, 'False': False, 'FALSE': False}


def _y_scalar(s):
    t = s.strip()
    if t in _Y_SCALAR:
        return _Y_SCALAR[t]
    if t.startswith(chr(39)) and t.endswith(chr(39)) and len(t) > 1:
        return t[1:-1].replace(chr(39) + chr(39), chr(39))
    if t.startswith('"') and t.endswith('"') and len(t) > 1:
        return json.loads(t)
    m = re.fullmatch(r'([+-]?[0-9]+)', t)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r'([+-]?(?:[0-9]+(?:[.][0-9]+)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?)', t)
    if m:
        return float(m.group(1))
    if t.startswith('[') and t.endswith(']'):  # flow sequence of scalars: [a, 1, true]
        inner = t[1:-1].strip()
        if any(ch in inner for ch in '[]{}'):
            raise ValueError('قوائم متداخلة مضمّنة غير مدعومة.')
        return [_y_scalar(x) for x in next(csv.reader([inner], skipinitialspace=True))] if inner else []
    if t.startswith(('[', '{')):
        raise ValueError('قيم مضمّنة غير مدعومة.')
    return t


def _yaml_parse(text):
    lines = [x.rstrip() for x in text.replace('\r\n', '\n').split('\n')]
    lines = [x for x in lines if x.strip() and not x.lstrip().startswith('#')]
    stack, root = [], None
    for no, line in enumerate(lines, 1):
        if ':' not in line:
            raise ValueError(f'السطر {no}: توقع key: value.')
        indent = len(line) - len(line.lstrip(' '))
        if line[indent:].startswith('- '):
            raise ValueError(f'السطر {no}: قوائم YAML غير مدعومة في هذا المحول.')
        key, _, val = line[indent:].partition(':')
        key = key.strip().strip('"').strip(chr(39))
        if not key:
            raise ValueError(f'السطر {no}: مفتاح فارغ.')
        val = val.strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1] if stack else None
        if parent is None:
            if root is None:
                root = {}
            cur = root
        else:
            if not isinstance(parent, dict):
                raise ValueError(f'السطر {no}: مفتاح فرعي داخل قيمة.')
            if indent == 0:
                raise ValueError(f'السطر {no}: مسافة بادئة غير متسقة.')
            cur = parent
        if val:
            if key in cur:
                raise ValueError(f'السطر {no}: مفتاح مكرر: {key}.')
            cur[key] = _y_scalar(val)
        else:
            existing = cur.get(key)
            if existing is not None and not isinstance(existing, dict):
                raise ValueError(f'السطر {no}: مفتاح له قيمة وفرع معًا: {key}.')
            d = existing if isinstance(existing, dict) else {}
            cur[key] = d
            stack.append((indent, d))
    if root is None:
        raise ValueError('YAML فارغ.')
    return root

@tool('yaml_to_json', 'تحويل YAML إلى JSON (محول فرعي يدعم كائنات متداخلة وقيم: نص، عدد، صحيح، منطقي، null؛ لا قوائم ولا قيم مضمّنة ولا مراسي). الحقول: text, indent (0-8، الافتراضي 2).',
      req={'text': 20000}, opt={'indent': 2})
def yaml_to_json(args):
    indent = K.integer(args, 'indent', 0, 8, 2)
    doc = _yaml_parse(K.need(args, 'text'))
    return json.dumps(doc, ensure_ascii=False, indent=indent or None, separators=None if indent else (',', ':'))


@tool('json_to_yaml', 'تحويل JSON إلى YAML بسيط (كائنات وقيم مسطحة ومتداخلة؛ المصفوفات بشرطات). الحقول: json, indent (1-4، الافتراضي 2).',
      req={'json': 20000}, opt={'indent': 2})
def json_to_yaml(args):
    doc = K.strict_loads(K.need(args, 'json'))
    ind = K.integer(args, 'indent', 1, 4, 2)
    pad = ' ' * ind
    out = []

    def scalar(v):
        if v is None:
            return 'null'
        if v is True:
            return 'true'
        if v is False:
            return 'false'
        if isinstance(v, (int, float)):
            return str(v)
        return chr(39) + str(v).replace(chr(39), chr(39) + chr(39)) + chr(39)

    def emit(node, pre):
        if isinstance(node, dict):
            for k, v in node.items():
                key = str(k)
                if isinstance(v, dict):
                    if v:
                        out.append(pre + key + ':')
                        emit(v, pre + pad)
                    else:
                        out.append(pre + key + ': {}')
                elif isinstance(v, list):
                    if v:
                        out.append(pre + key + ':')
                        for item in v:
                            out.append(pre + pad + '- ' + (scalar(item) if not isinstance(item, (dict, list)) else ''))
                            if isinstance(item, dict):
                                emit(item, pre + pad + pad)
                    else:
                        out.append(pre + key + ': []')
                else:
                    out.append(pre + key + ': ' + scalar(v))
        elif isinstance(node, list):
            for item in node:
                out.append(pre + '- ' + (scalar(item) if not isinstance(item, (dict, list)) else ''))
                if isinstance(item, dict):
                    emit(item, pre + pad)
    emit(doc, '')
    return NL.join(out)


# ------------------------------------------------------------------ misc data helpers
@tool('cidr_splitter', 'تقسيم CIDR إلى شبكات فرعية بحجم معين. الحقول: cidr (مثل 10.0.0.0/24), size (من 1 إلى 32).',
      req={'cidr': 40}, opt={'size': 3})
def cidr_splitter(args):
    cidr = K.need(args, 'cidr', limit=40).strip()
    m = re.fullmatch(r'([0-9]{1,3}(?:[.][0-9]{1,3}){3})/([0-9]{1,2})', cidr)
    if not m:
        raise ValueError('CIDR غير صالح.')
    ip, prefix = m.group(1), int(m.group(2))
    if prefix > 32 or any(int(o) > 255 for o in ip.split('.')):
        raise ValueError('CIDR غير صالح.')
    size = K.integer(args, 'size', 1, 32)
    if size < prefix:
        raise ValueError('size أصغر من بادئة الشبكة الأصلية.')
    def to_int(s):
        return sum(int(o) << (8 * (3 - i)) for i, o in enumerate(s.split('.')))
    base = to_int(ip)
    base &= ~((1 << (32 - prefix)) - 1)
    step = 1 << (32 - size)
    count = 1 << (size - prefix)
    if count > 256:
        raise ValueError('عدد الشبكات الفرعية كبير جدًا (الحد 256).')
    out = []
    for i in range(count):
        n = base + i * step
        out.append('.'.join(str((n >> (8 * (3 - k))) & 255) for k in range(4)) + '/' + str(size))
    return NL.join(out)


@tool('ip_range_to_cidr', 'تحويل نطاق عناوين IPv4 (من-إلى) إلى أصغر شبكات CIDR مغطية. الحقول: start, end.',
      req={'start': 20, 'end': 20})
def ip_range_to_cidr(args):
    def parse(s):
        m = re.fullmatch(r'([0-9]{1,3}(?:[.][0-9]{1,3}){3})', s.strip())
        if not m or any(int(o) > 255 for o in s.split('.')):
            raise ValueError('عنوان IPv4 غير صالح: ' + s[:40])
        return sum(int(o) << (8 * (3 - i)) for i, o in enumerate(s.split('.')))
    lo, hi = parse(K.need(args, 'start', limit=20)), parse(K.need(args, 'end', limit=20))
    if lo > hi:
        raise ValueError('start أكبر من end.')
    out = []
    while lo <= hi:
        n = 0
        while n < 32:
            size = 1 << (32 - n)
            if lo % size == 0 and lo + size - 1 <= hi:
                break
            n += 1
        out.append('.'.join(str((lo >> (8 * (3 - k))) & 255) for k in range(4)) + '/' + str(n))
        lo += 1 << (32 - n)
    return NL.join(out)


@tool('semver_compare', 'مقارنة إصدارين وفق Semantic Versioning: أكبر أو أصغر أو متساوٍ، مع تجاهل بيانات التعريف. الحقول: a, b.',
      req={'a': 60, 'b': 60})
def semver_compare(args):
    def parts(s):
        s = s.strip()
        if s[:1].lower() == 'v':
            s = s[1:]
        core, _, pre = s.partition('-')
        nums = core.split('.')
        if not 1 <= len(nums) <= 3 or not all(re.fullmatch(r'[0-9]+', n) for n in nums):
            raise ValueError('إصدار غير صالح: ' + s[:40])
        return ([int(n) for n in nums] + [0] * (3 - len(nums)), pre.split('.') if pre else [])
    def key(p):
        core, pre = p
        if not pre:
            return (core, (1,))
        ids = []
        for x in pre:
            if re.fullmatch(r'[0-9]+', x):
                ids.append((0, int(x)))
            else:
                ids.append((1, x))
        return (core, (0,) + tuple(ids))
    a, b = parts(K.need(args, 'a', limit=60)), parts(K.need(args, 'b', limit=60))
    ka, kb = key(a), key(b)
    if ka == kb:
        return 'متساويان'
    return 'أكبر' if ka > kb else 'أصغر'


@tool('conventional_commit', 'تنسيق رسالة commit تقليدية: type(scope): summary + body اختياري. الحقول: type (feat|fix|chore|docs|refactor|test|perf|ci|build|style|revert)، summary, scope, body.',
      req={'type': 10, 'summary': 200}, opt={'scope': 100, 'body': 5000})
def conventional_commit(args):
    typ = K.pick(args, 'type', ('feat', 'fix', 'chore', 'docs', 'refactor', 'test', 'perf', 'ci', 'build', 'style', 'revert'), 'feat')
    summary = K.need(args, 'summary', limit=200).strip()
    if len(summary) > 100:
        raise ValueError('الملخص أطول من 100 حرف.')
    scope = K.opt(args, 'scope', '', 100).strip()
    body = K.opt(args, 'body', '', 5000).strip()
    head = typ + ('(' + scope + ')' if scope else '') + ': ' + summary
    return head + (NL + NL + body if body else '')

FUNCS, S = _T.register(globals())
