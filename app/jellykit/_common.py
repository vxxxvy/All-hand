'''Shared plumbing for the batch-3 jellykit modules (devtext, devdata, finstats).

Same rules as batches 1 and 2: every tool is a pure local computation (stdlib only, no network, no files, no
processes). Each public callable is gated: it runs only when the tool registry admitted that very tool
(tool_contract.GATEWAY). Bad input is a returned error text starting with the error mark, never an exception.
'''
from __future__ import annotations

import json
import math
import re
from decimal import ROUND_HALF_UP, Decimal

MAX_IN = 20000
OUT_MAX = 19000
NL = chr(10)
DIGITS = {0x660 + i: 0x30 + i for i in range(10)}
DIGITS.update({0x6F0 + i: 0x30 + i for i in range(10)})
WORD = re.compile(r'[^\W_]+')
_NUM = re.compile(r'[+-]?(?:[0-9]+(?:[.][0-9]+)?|[.][0-9]+)')
_THOUSANDS = re.compile(r'[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:[.][0-9]+)?')


def txt(v, what='النص', limit=MAX_IN):
    if v is None:
        return ''
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        raise ValueError(what + ' غير صالح.')
    s = str(v)
    if len(s) > limit:
        raise ValueError(what + ' طويل جدًا (الحد ' + str(limit) + ' حرفًا).')
    return s


def need(args, key, what=None, limit=MAX_IN):
    s = txt(args.get(key), what or key, limit)
    if not s.strip():
        raise ValueError((what or key) + ' مطلوب.')
    return s


def opt(args, key, default='', limit=MAX_IN):
    s = txt(args.get(key), key, limit)
    return s if s.strip() else default


def flag(args, key, default=False):
    v = txt(args.get(key), key, 20).strip().lower()
    if v == '':
        return default
    if v in ('yes', 'true', '1', 'y', 'نعم'):
        return True
    if v in ('no', 'false', '0', 'n', 'لا'):
        return False
    raise ValueError(key + ': استخدم yes أو no.')


def pick(args, key, choices, default):
    v = txt(args.get(key), key, 40).strip().lower() or default
    if v not in choices:
        raise ValueError(key + ': القيم المسموحة: ' + ', '.join(choices) + '.')
    return v


def parse_decimal(raw, what='القيمة'):
    s = str(raw).strip().translate(DIGITS)
    if _THOUSANDS.fullmatch(s):
        s = s.replace(',', '')
    if len(s) > 40 or not _NUM.fullmatch(s):
        raise ValueError(what + ' ليس رقمًا صالحًا.')
    return Decimal(s)


def dec(args, key, lo=-10 ** 15, hi=10 ** 15, default=None, what=None):
    name = what or key
    raw = args.get(key)
    if raw is None or str(raw).strip() == '':
        if default is None:
            raise ValueError(name + ' مطلوب.')
        return Decimal(str(default))
    d = parse_decimal(txt(raw, name, 60), name)
    if lo is not None and d < Decimal(str(lo)):
        raise ValueError(name + ' أقل من الحد الأدنى ' + str(lo) + '.')
    if hi is not None and d > Decimal(str(hi)):
        raise ValueError(name + ' أكبر من الحد الأقصى ' + str(hi) + '.')
    return d


def integer(args, key, lo, hi, default=None, what=None):
    d = dec(args, key, lo, hi, default, what)
    if d != d.to_integral_value():
        raise ValueError((what or key) + ' يجب أن يكون عددًا صحيحًا.')
    return int(d)


def fmt(d, places=2):
    q = Decimal(1).scaleb(-places)
    s = format(Decimal(d).quantize(q, rounding=ROUND_HALF_UP), ',.' + str(places) + 'f')
    if s.startswith('-') and not s.strip('-0.,'):
        s = s[1:]
    return s


def trim(d):
    d = Decimal(d)
    return '0' if d == 0 else format(d.normalize(), 'f')


def strict_loads(s):
    '''JSON with no NaN, Infinity or numbers that overflow to infinity (same rule as batch 2).'''
    def bad(c):
        raise ValueError('ثابت JSON غير قياسي غير مقبول: ' + c)

    def fl(x):
        v = float(x)
        if not math.isfinite(v):
            raise ValueError('رقم خارج النطاق: ' + x[:30])
        return v
    return json.loads(s, parse_constant=bad, parse_float=fl)


def _safe(fn):
    '''Bad input is a returned error text, never an exception: the contract verifier treats it as a failed call.

    No functools.wraps on purpose: it would attach __wrapped__, handing the ungated function back out.'''
    def wrapper(args):
        if not isinstance(args, dict):
            return 'خطأ: المدخل يجب أن يكون كائنًا.'
        try:
            r = str(fn(args))
        except ValueError as e:
            return 'خطأ: ' + str(e)
        except (ArithmeticError, UnicodeError, RecursionError):
            return 'خطأ: النتيجة أو المدخل خارج النطاق المسموح.'
        if not r.strip():
            return 'لا توجد نتيجة.'
        return r if len(r) <= OUT_MAX else r[:OUT_MAX] + '...'
    wrapper.__name__ = getattr(fn, '__name__', 'tool')
    wrapper.__qualname__ = wrapper.__name__
    wrapper.__doc__ = getattr(fn, '__doc__', None)
    return wrapper


def _gated(name: str, fn):
    '''The callable itself refuses to run unless the tool registry admitted this very tool (tool_contract.GATEWAY).

    Deliberately not functools.wraps: that would expose the raw function as __wrapped__.'''
    def guarded(args):
        from app.tool_contract import ERROR_MARK, GATEWAY  # lazy: tool_contract imports app.jellykit.contracts
        if GATEWAY.get() != name:
            return f"{ERROR_MARK}: تنفيذ مباشر للأداة '{name}' خارج سجل الأدوات مرفوض؛ لم يُنفَّذ شيء."
        return fn(args)
    guarded.__name__ = guarded.__qualname__ = name
    guarded.__doc__ = fn.__doc__
    return guarded


class Table:
    '''Collects (implementation, description, schema) per tool name; register() publishes the gated callables.

    The undecorated functions live only in the private ``_impl`` map and register() empties it, so after
    publication no class- or module-level handle to an ungated implementation survives (a caller cannot reach
    a tool's body without going through tool_contract.GATEWAY).
    '''

    __slots__ = ('_impl', 'desc', 'schema')

    def __init__(self):
        self._impl = {}
        self.desc = {}
        self.schema = {}

    def tool(self, name, desc, req=None, opt=None):
        def deco(fn):
            props = {}
            for k, hi in (req or {}).items():
                props[k] = {'type': 'string', 'minLength': 1, 'maxLength': hi}
            for k, hi in (opt or {}).items():
                props[k] = {'type': 'string', 'minLength': 0, 'maxLength': hi}
            if name in self._impl:
                raise RuntimeError('duplicate tool ' + name)
            self._impl[name] = fn
            self.desc[name] = desc
            self.schema[name] = {'type': 'object', 'required': list(req or {}), 'properties': props}
            return fn
        return deco

    def register(self, namespace):
        funcs = {}
        impl = self._impl
        try:
            for name, fn in impl.items():
                guarded = _gated(name, _safe(fn))
                funcs[name] = {'desc': self.desc[name], 'arg': 'spec', 'fn': guarded}
                namespace[name] = guarded  # the public module attribute is the guarded callable, never the raw function
        finally:
            impl.clear()  # no surviving map of ungated implementations
        return funcs, dict(self.schema)
