"""RTP counters are 32 bits wide; subtract them through one signed helper.

The counter wraps every 49.7 h at 24 kHz.  A plain ``a - b`` across the wrap is
wrong by that much, and each new private helper is one more place to get it
wrong.  This test reads the source and fails on a new one of either.

Use ``ka9q.slot_clock.rtp_diff``.  A difference that is not of raw 32-bit counters (both
unwrapped, or both small offsets) takes ``# rtp-plain: <why>`` on its line.

PLAIN and HELPERS list what stood on 2026-12-16.  They only shrink.
"""
import ast
import re
import warnings
from pathlib import Path

import ka9q

# The package as imported: the publish job tests the built wheel, with no
# source tree beside the tests.
SOURCE = Path(ka9q.__file__).resolve().parent

PLAIN = frozenset([
])
HELPERS = frozenset([
    "resequencer.py: _ts_gap",
    "resequencer.py: s32",
    "slot_clock.py: rtp_diff",
])

COUNTER = re.compile(r"(^|_)rtp(\d|_|$)|timesnap", re.I)
#: rates, lengths and times that carry "rtp" in their names
NOT_A_COUNTER = re.compile(r"(utc|time|_s|_ms|_ns|rate|len|count|size|port)$", re.I)


def _number(node, names):
    """Value of a literal or constant: 0xFFFFFFFF, 2**32, 1 << 31, _WRAP // 2."""
    try:
        value = eval(compile(ast.Expression(node), "", "eval"), {"__builtins__": {}}, names)
        return value if isinstance(value, int) else None
    except Exception:
        return None


def _is_counter(node):
    while (isinstance(node, ast.Call) and len(node.args) == 1 and re.match(
            r"u?int|float", getattr(node.func, "attr", getattr(node.func, "id", "")))):
        node = node.args[0]
    while isinstance(node, ast.Subscript):
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return _named(key.value)
        node = node.value
    if isinstance(node, ast.Attribute):
        return _named(node.attr)
    return isinstance(node, ast.Name) and _named(node.id)


def _named(name):
    return bool(COUNTER.search(name)) and not NOT_A_COUNTER.search(name)


def _leaves(node):
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
        return _leaves(node.left) + _leaves(node.right)
    return [node]


def scan(text):
    """(plain subtractions, helper definitions) in one file's source."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)    # not this test's business
        tree = ast.parse(text)
    lines = text.splitlines()
    plain, helpers, safe, consts = set(), set(), set(), {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            consts[node.targets[0].id] = _number(node.value, consts)
    for node in ast.walk(tree):
        # Folded on the spot: (a - b) & MASK, (a - b + H) % M, helper(a - b).
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.Mod)):
            safe |= {id(n) for n in ast.walk(node.left)}
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if re.search(r"signed|s32", name):
                safe |= {id(n) for a in node.args for n in ast.walk(a)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)
                and id(node) not in safe
                and any(map(_is_counter, _leaves(node.left)))
                and any(map(_is_counter, _leaves(node.right)))
                and not any(re.search(r"# rtp-plain: \S", line) for line in
                            lines[node.lineno - 1:node.end_lineno])):
            plain.add(ast.unparse(node))
        # A short function that folds at 2**31 and 2**32 is a private helper.
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and len([s for s in node.body if not (
                    isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))]) <= 4
                and any(isinstance(n, ast.Sub) for n in ast.walk(node))
                and 2**31 in (found := {_number(n, consts) for n in ast.walk(node)
                                        if isinstance(n, (ast.Constant, ast.BinOp, ast.Name))})
                and found & {2**32, 2**32 - 1}):
            helpers.add(node.name)
    return plain, helpers


def tree_findings():
    plain, helpers = set(), set()
    for path in sorted(SOURCE.rglob("*.py")):
        p, h = scan(path.read_text())
        where = path.relative_to(SOURCE)
        plain |= {f"{where}: {x}" for x in p}
        helpers |= {f"{where}: {x}" for x in h}
    return plain, helpers


def test_no_new_plain_subtraction_of_counters():
    new = tree_findings()[0] - PLAIN
    assert not new, f"use the signed helper, or '# rtp-plain: <why>': {sorted(new)}"


def test_no_new_private_helper():
    new = tree_findings()[1] - HELPERS
    assert not new, f"import the shared helper instead of: {sorted(new)}"


def test_the_lists_only_hold_what_still_stands():
    plain, helpers = tree_findings()
    gone = (PLAIN - plain) | (HELPERS - helpers)
    assert not gone, f"fixed or moved; drop from the list: {sorted(gone)}"


def test_planted_cases():
    plain, helpers = scan('''
def seconds(self, rtp, o):
    a = rtp - self.rtp_ref
    b = (int(o["start_rtp"]) - int(self._last_rtp[-1])) / 24000
    c = (rtp - self.rtp_ref) & 0xFFFFFFFF
    d = (rtp - self.rtp_ref + 2**31) % 2**32 - 2**31
    e = wrapped_signed32(rtp - self.rtp_ref)
    f = self.last_rtp - self.first_rtp  # rtp-plain: both unwrapped
    g = self.last_rtp - self.first_rtp  # rtp-plain:
    h = rtp - 3 * 24000
    i = self.rtp_time - self.rtp_start_time
    j = n_start - n_stop
    k = rtp0 + n - self._epoch_rtp

def fold(x):
    """One more private copy."""
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x

_WRAP = 1 << 32
_HALF = _WRAP // 2

def named(a, b):
    return (a - b + _HALF) % _WRAP - _HALF

def mask(x):
    return x & 0xFFFFFFFF

def labelled(reg, other, rtp):
    return reg.utc_for(rtp) - other.utc_for(rtp)
''')
    assert plain == {
        "rtp - self.rtp_ref",
        "int(o['start_rtp']) - int(self._last_rtp[-1])",
        "self.last_rtp - self.first_rtp",
        "rtp0 + n - self._epoch_rtp"}
    assert helpers == {"fold", "named"}
