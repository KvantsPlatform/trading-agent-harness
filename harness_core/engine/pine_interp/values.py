from __future__ import annotations


class _Na:
    _instance = None
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance
    def __repr__(self): return "na"
    def __bool__(self): return False
    def __eq__(self, other): return isinstance(other, _Na)
    def __hash__(self): return 0


NA = _Na()


def is_na(value) -> bool:
    return isinstance(value, _Na)


def na_add(a, b): return NA if is_na(a) or is_na(b) else a + b
def na_sub(a, b): return NA if is_na(a) or is_na(b) else a - b
def na_mul(a, b): return NA if is_na(a) or is_na(b) else a * b
def na_div(a, b):
    if is_na(a) or is_na(b) or b == 0: return NA
    return a / b
def na_mod(a, b):
    if is_na(a) or is_na(b) or b == 0: return NA
    return a % b
def na_neg(a): return NA if is_na(a) else -a


def _both_concrete(a, b): return not (is_na(a) or is_na(b))

def na_lt(a, b): return False if not _both_concrete(a, b) else a < b
def na_le(a, b): return False if not _both_concrete(a, b) else a <= b
def na_gt(a, b): return False if not _both_concrete(a, b) else a > b
def na_ge(a, b): return False if not _both_concrete(a, b) else a >= b
def na_eq(a, b):
    if is_na(a) and is_na(b): return True
    if is_na(a) or is_na(b): return False
    return a == b
def na_neq(a, b): return not na_eq(a, b)

def _bool(v): return False if is_na(v) else bool(v)
def na_and(a, b): return _bool(a) and _bool(b)
def na_or(a, b): return _bool(a) or _bool(b)
def na_not(a): return False if is_na(a) else not _bool(a)
