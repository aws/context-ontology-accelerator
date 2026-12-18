# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier 1 grammar regression comparator: the canonical intent DSL, rendered, parsed and normalized.

normalize() is the only comparator. It parses a DSL string into the spec-shaped
structure used by render() and renders it back canonically, so spacing, keyword
case, AND/OR argument order, filter order, group order, quoting and numeric
trailing zeros do not change equality.

Declines may be written decline(<kind>) or decline(<kind>: <detail>);
normalize() accepts both and returns decline(<kind>).
"""

import re
from decimal import Decimal

OUTPUTS = ("count", "members", "aggregate", "grouped")
GRAINS = ("month", "quarter", "year")
PARAM_SYM = {"eq": "=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
SYM_OP = {"=": "eq", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}
FILTER_SYM = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_NUMBER = re.compile(r"-?\d+(\.\d+)?\Z")
_SPECIAL = set('()[],|;=<>@"')
_BARE_UNSAFE = set(',[]|;()=<>@"')
_DECLINE = re.compile(r"\s*decline\s*\(\s*([A-Za-z_]+)\s*(?::.*)?\)\s*\Z", re.S)


def _number(text):
    return format(Decimal(text).normalize(), "f")


def fmt(value):
    """Canonical text of one DSL value."""
    if isinstance(value, bool):
        raise TypeError("booleans are not DSL values")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (float, Decimal)):
        return _number(str(value))
    text = str(value)
    if _NUMBER.match(text):
        return _number(text)
    if text == "" or any(c.isspace() for c in text) or any(c in _BARE_UNSAFE for c in text):
        return '"' + text + '"'
    return text


def render_atom(node):
    cond = node["condition"]
    if node.get("preset"):
        return f"{cond}@{node['preset']}"
    params = node.get("params") or {}
    if not params:
        return cond
    parts = []
    for name in sorted(params):
        spec = params[name]
        op = spec["op"]
        if op == "between":
            lo, hi = spec["value"]
            parts.append(f"{name} between {fmt(lo)}..{fmt(hi)}")
        else:
            parts.append(f"{name}{PARAM_SYM[op]}{fmt(spec['value'])}")
    return f"{cond}[{', '.join(parts)}]"


def render_expr(node):
    op = node["op"]
    if op == "ATOM":
        return render_atom(node)
    if op == "NOT":
        return f"NOT({render_expr(node['args'][0])})"
    if op in ("AND", "OR"):
        args = sorted(render_expr(a) for a in node["args"])
        return f"{op}({', '.join(args)})"
    raise ValueError(f"unknown condition node {op!r}")


def render_filter(flt):
    dim, op, values = flt["dimension"], flt["op"], flt["values"]
    if op == "eq":
        return f"{dim}={fmt(values[0])}"
    if op in ("in", "not_in"):
        word = "in" if op == "in" else "not in"
        return f"{dim} {word} [{','.join(sorted(fmt(v) for v in values))}]"
    if op in FILTER_SYM:
        return f"{dim}{FILTER_SYM[op]}{fmt(values[0])}"
    if op == "between":
        return f"{dim} between {fmt(values[0])}..{fmt(values[1])}"
    raise ValueError(f"unknown filter op {op!r}")


def render(spec):
    """Canonical one-line DSL for a non-decline intent spec."""
    output = spec["output"]
    if output not in OUTPUTS:
        raise ValueError(f"unknown output {output!r}")
    metric = spec.get("metric")
    target = metric["name"] if metric else "count customer"
    conds = spec.get("conditions")
    cond_text = render_expr(conds) if conds else "-"
    filters = sorted(render_filter(f) for f in (spec.get("dim_filters") or []))
    filter_text = ";".join(filters) if filters else "-"
    groups = spec.get("group_by") or []
    group_text = ("by " + ", ".join(sorted(groups))) if groups else "-"
    t = spec.get("time")
    if t:
        time_text = f"{t['from']}..{t['to']}"
        if t.get("grain"):
            time_text += f" per {t['grain']}"
    else:
        time_text = "-"
    return f"{output}({target} | {cond_text} | {filter_text} | {group_text} | {time_text})"


def render_decline(kind, detail):
    return f"decline({kind}: {detail})"


# ---------------------------------------------------------------- parsing


def tokenize(text):
    toks = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == '"':
            j = text.find('"', i + 1)
            if j < 0:
                raise ValueError("unterminated quoted value")
            toks.append(("str", text[i + 1 : j]))
            i = j + 1
            continue
        two = text[i : i + 2]
        if two in (">=", "<="):
            toks.append(("op", two))
            i += 2
            continue
        if c in _SPECIAL:
            toks.append(("op", c))
            i += 1
            continue
        j = i
        while j < n and not text[j].isspace() and text[j] not in _SPECIAL:
            j += 1
        toks.append(("word", text[i:j]))
        i = j
    return toks


class _Parser:
    def __init__(self, text):
        self.t = tokenize(text)
        self.i = 0

    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else (None, None)

    def next(self):
        tok = self.peek()
        if tok[0] is None:
            raise ValueError("unexpected end of DSL")
        self.i += 1
        return tok

    def is_op(self, val, k=0):
        return self.peek(k) == ("op", val)

    def is_word(self, val=None, k=0):
        kind, text = self.peek(k)
        return kind == "word" and (val is None or text.lower() == val)

    def expect_op(self, val):
        tok = self.next()
        if tok != ("op", val):
            raise ValueError(f"expected {val!r}, got {tok[1]!r}")

    def word(self):
        kind, text = self.next()
        if kind != "word":
            raise ValueError(f"expected a word, got {text!r}")
        return text

    def value(self):
        kind, text = self.next()
        if kind not in ("word", "str"):
            raise ValueError(f"expected a value, got {text!r}")
        return text


def _split_range(text):
    if ".." not in text:
        raise ValueError(f"expected lo..hi, got {text!r}")
    lo, hi = text.split("..", 1)
    return lo, hi


def _collect_until(p, stop):
    parts = []
    while not stop():
        parts.append(p.next()[1])
    return "".join(parts)


def _check_arity(op, args):
    if op == "NOT" and len(args) != 1:
        raise ValueError("NOT takes one argument")
    if op in ("AND", "OR") and len(args) < 2:
        raise ValueError(f"{op} takes at least two arguments")


def _parse_logical(p):
    op = p.next()[1].upper()
    p.expect_op("(")
    args = [_parse_expr(p)]
    while p.is_op(","):
        p.next()
        args.append(_parse_expr(p))
    p.expect_op(")")
    _check_arity(op, args)
    return {"op": op, "args": args}


def _parse_param_value(p, pname):
    if p.is_word("between"):
        p.next()
        lo, hi = _split_range(_collect_until(p, lambda: p.is_op("]") or p.is_op(",")))
        return {"op": "between", "value": [lo, hi]}
    tok = p.next()
    if tok[0] != "op" or tok[1] not in SYM_OP:
        raise ValueError(f"expected a comparison after {pname!r}")
    return {"op": SYM_OP[tok[1]], "value": p.value()}


def _parse_params(p):
    params = {}
    while True:
        pname = p.word().lower()
        params[pname] = _parse_param_value(p, pname)
        if p.is_op(","):
            p.next()
            continue
        break
    p.expect_op("]")
    return params


def _parse_atom(p):
    name = p.word().lower()
    params = {}
    preset = None
    if p.is_op("["):
        p.next()
        params = _parse_params(p)
    elif p.is_op("@"):
        p.next()
        preset = p.word().lower()
    return {"op": "ATOM", "condition": name, "params": params, "preset": preset}


def _parse_expr(p):
    kind, text = p.peek()
    if kind == "word" and text.lower() in ("and", "or", "not") and p.is_op("(", 1):
        return _parse_logical(p)
    return _parse_atom(p)


def _parse_list(p):
    p.expect_op("[")
    values = [p.value()]
    while p.is_op(","):
        p.next()
        values.append(p.value())
    p.expect_op("]")
    return values


def _parse_filter(p):
    dim = p.word().lower()
    if p.is_op("="):
        p.next()
        return {"dimension": dim, "op": "eq", "values": [p.value()]}
    kind, text = p.peek()
    if kind == "op" and text in (">", ">=", "<", "<="):
        p.next()
        return {"dimension": dim, "op": SYM_OP[text], "values": [p.value()]}
    if p.is_word("in"):
        p.next()
        return {"dimension": dim, "op": "in", "values": _parse_list(p)}
    if p.is_word("not"):
        p.next()
        if not p.is_word("in"):
            raise ValueError("expected 'not in'")
        p.next()
        return {"dimension": dim, "op": "not_in", "values": _parse_list(p)}
    if p.is_word("between"):
        p.next()
        parts = []
        while not (p.is_op(";") or p.is_op("|") or p.is_op(")")):
            parts.append(p.next()[1])
        lo, hi = _split_range("".join(parts))
        return {"dimension": dim, "op": "between", "values": [lo, hi]}
    raise ValueError(f"cannot parse filter on {dim!r}")


def _dash_before(p, sep):
    """Consume a '-' placeholder when it is followed by the section separator."""
    if p.is_word("-") and p.is_op(sep, 1):
        p.next()
        return True
    return False


def _parse_target(p):
    target = " ".join(_collect_words_until(p, "|")).lower()
    if not target:
        raise ValueError("empty target")
    return None if target == "count customer" else {"name": target, "agg": None}


def _collect_words_until(p, sep):
    words = []
    while not p.is_op(sep):
        words.append(p.word())
    return words


def _parse_filters(p):
    if _dash_before(p, "|"):
        return []
    filters = [_parse_filter(p)]
    while p.is_op(";"):
        p.next()
        filters.append(_parse_filter(p))
    return filters


def _parse_groups(p):
    if _dash_before(p, "|"):
        return []
    if not p.is_word("by"):
        raise ValueError("expected 'by' or '-' in grouping")
    p.next()
    groups = [p.word().lower()]
    while p.is_op(","):
        p.next()
        groups.append(p.word().lower())
    return groups


def _parse_time(p):
    if _dash_before(p, ")"):
        return None
    frm, to = _split_range(_collect_until(p, lambda: p.is_op(")") or p.is_word("per")))
    grain = None
    if p.is_word("per"):
        p.next()
        grain = p.word().lower()
        if grain not in GRAINS:
            raise ValueError(f"unknown grain {grain!r}")
    return {"dimension": "order.order_date", "from": frm, "to": to, "grain": grain}


def parse(text):
    """Parse a non-decline DSL string into a render()-compatible spec dict."""
    p = _Parser(text.strip())
    output = p.word().lower()
    if output not in OUTPUTS:
        raise ValueError(f"unknown output {output!r}")
    p.expect_op("(")
    metric = _parse_target(p)
    p.expect_op("|")
    conds = None if _dash_before(p, "|") else _parse_expr(p)
    p.expect_op("|")
    filters = _parse_filters(p)
    p.expect_op("|")
    groups = _parse_groups(p)
    p.expect_op("|")
    time = _parse_time(p)
    p.expect_op(")")
    if p.i != len(p.t):
        raise ValueError("trailing text after DSL")
    return {
        "output": output,
        "metric": metric,
        "conditions": conds,
        "dim_filters": filters,
        "group_by": groups,
        "time": time,
    }


def normalize(text):
    """Canonical form used for every DSL equality check."""
    m = _DECLINE.match(text)
    if m:
        return "decline(" + m.group(1).lower() + ")"
    return render(parse(text))
