"""C++/statement numeric bound parsers and statement-validator consistency mixin."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from ..utils.communication_runner import safe_resolve_under_root
from ..utils.smt_constraints import (
    _MAX_EXPR_ABS as _MAX_EXPR_ABS,
)
from ..utils.smt_constraints import (
    _MAX_INT_LITERAL_DIGITS as _MAX_INT_LITERAL_DIGITS,
)
from ..utils.smt_constraints import (
    audit_manifest_constraints,
    check_constraints_header_drift,
    parse_cpp_header_constants,
    parse_cpp_int_expr,
    safe_int_token,
    split_top_level_op,
    strip_outer_parens,
)
from ..workflow.models import AutoCodeManifest
from .audit_discovery import _AuditDiscoveryMixin
from .complexity import extract_constraint_numbers

# Preserve internal helper names re-exported by tools/audit.py
_strip_outer_parens = strip_outer_parens
_safe_int_token = safe_int_token
_split_top_level_op = split_top_level_op
_parse_cpp_int_expr = parse_cpp_int_expr


def _extract_statement_numeric_bounds(content: str) -> set[int]:
    """Extract numeric bounds from Markdown/LaTeX statements (10^k, a\\times 10^k, 2^k, 1e9, commas, ints)."""
    bounds: set[int] = set()
    # Strip fenced code blocks so sample inputs/outputs do not mask missing statement bounds
    text = re.sub(r"(?s)```.*?```", " ", content)
    text = re.sub(r"(?s)~~~.*?~~~", " ", text)
    # Normalize LaTeX spacing commands (e.g. 1\,000\,000 -> 1000000, 2\,\times\,10^5 -> 2 \times 10^5)
    text = re.sub(r"(?<=\d)\\[,;:](?=\d)", "", text)
    text = re.sub(r"\\[,;:]", " ", text)

    # 1. a \times 10^{k} or a \cdot 10^k or a * 10^{k} (optionally ± c)
    for m in re.finditer(
        r"(\d{1,12}(?:\.\d{1,12})?)\s*(?:\\times|\\cdot|\*)\s*10\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        text,
    ):
        exp = int(m.group(2))
        if exp <= 18:
            try:
                val = float(m.group(1)) * (10**exp)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(val) and abs(val - round(val)) < 1e-6:
                base_int = int(round(val))
                bounds.add(base_int)
                if m.group(3) and m.group(4):
                    delta = int(m.group(4))
                    bounds.add(base_int + delta if m.group(3) == "+" else base_int - delta)
    # 2. Bare 10^{k} or 10^k (optionally ± c, e.g. 10^9 + 7 or 10^9 - 1)
    for m in re.finditer(
        r"(?<![\d.])10\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        text,
    ):
        exp = int(m.group(1))
        if exp <= 18:
            base = 10**exp
            bounds.add(base)
            if m.group(2) and m.group(3):
                delta = int(m.group(3))
                bounds.add(base + delta if m.group(2) == "+" else base - delta)
    # 3. Powers of 2: 2^{k} or 2^k (optionally ± c)
    for m in re.finditer(
        r"(?<![\d.])2\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        text,
    ):
        exp = int(m.group(1))
        if exp <= 62:
            base = 1 << exp
            bounds.add(base)
            if m.group(2) and m.group(3):
                delta = int(m.group(3))
                bounds.add(base + delta if m.group(2) == "+" else base - delta)
    # 4. Scientific notation: 1e5, 2e5, 1e9
    for m in re.finditer(
        r"(?<![A-Za-z0-9_])(\d{1,12}(?:\.\d{1,12})?)[eE]\+?(\d{1,2})(?![A-Za-z0-9_])",
        text,
    ):
        exp = int(m.group(2))
        if exp <= 18:
            try:
                val = float(m.group(1)) * (10**exp)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(val) and abs(val - round(val)) < 1e-6:
                bounds.add(int(round(val)))
    # 5. Comma-separated numbers: 200,000 / 1,000,000,000
    for m in re.finditer(r"(?<![\d,])\d{1,3}(?:,\d{3}){1,6}(?!\d)", text):
        try:
            bounds.add(int(m.group(0).replace(",", "")))
        except ValueError:
            pass
    # 6. Plain integers
    for m in re.finditer(r"(?<![A-Za-z0-9_])(\d{1,19})(?![A-Za-z0-9_])", text):
        try:
            bounds.add(int(m.group(1)))
        except ValueError:
            pass
    return bounds


def _split_call_args(text: str, open_paren_idx: int) -> list[str] | None:
    """Split a parenthesized C++ call argument list starting at ``open_paren_idx``."""
    if open_paren_idx >= len(text) or text[open_paren_idx] != "(":
        return None
    args: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str = False
    in_char = False
    i = open_paren_idx + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if in_char:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == "'":
                in_char = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cur.append(ch)
        elif ch == "'":
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < n else ""
            if prev.isdigit() and nxt.isdigit():
                cur.append(ch)
            else:
                in_char = True
                cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            if depth == 0:
                args.append("".join(cur).strip())
                return args
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    return None


def _clean_symbolic_cpp_bound(raw: str, constants: dict[str, int]) -> str | None:
    """Normalize a non-constant C++ bound expression into an arithmetic string for SMT parsing."""
    s = strip_outer_parens(raw)
    if not s or len(s) > 128:
        return None
    # Reject function calls (except simple type casts), array indexing, division, ternary, bitwise
    s = re.sub(r"\(\s*(?:long\s+long|long|int|int64_t|int32_t|uint64_t|uint32_t|size_t|ll)\s*\)", " ", s)
    s = s.replace("'", "")
    s = re.sub(r"\b(\d+)[uUlL]+\b", r"\1", s)
    if any(ch in s for ch in ("[", "]", "{", "}", "/", "?", ":", "<", ">", "&", "|", "^", "~")):
        return None
    if re.search(r"[A-Za-z_]\w*\s*\(", s):
        return None
    # Substitute known C++ constants cleanly
    if constants:
        def _sub_const(m: re.Match[str]) -> str:
            ident = m.group(0)
            return str(constants[ident]) if ident in constants else ident

        s = re.sub(r"\b[A-Za-z_]\w*\b", _sub_const, s)
    s = " ".join(s.split())
    if not re.fullmatch(r"[A-Za-z0-9_+\-*() ]+", s):
        return None
    if not re.search(r"\b[A-Za-z_]\w*\b", s):
        return None
    return s


def _extract_validator_bounds(val_path: Path) -> list[dict[str, Any]]:
    """Extract constant and symbolic upper/lower bounds from testlib inf.readInt/readLong calls in val.cpp."""
    if not val_path.is_file():
        return []
    try:
        src = val_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    # Strip // line comments and /* */ block comments
    no_comments = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    no_comments = re.sub(r"//[^\n]*", "", no_comments)

    constants: dict[str, int] = {}
    if re.search(r'#\s*include\s+"(?:files/)?constraints\.h"', no_comments):
        safe_hdr = safe_resolve_under_root(str(val_path.parent), "constraints.h")
        if safe_hdr is not None and Path(safe_hdr).is_file():
            try:
                hdr_text = Path(safe_hdr).read_text(encoding="utf-8", errors="replace")
            except OSError:
                hdr_text = ""
            if hdr_text:
                constants.update(parse_cpp_header_constants(hdr_text))
    for m in re.finditer(
        r"(?:const|constexpr)\s+(?:unsigned\s+|signed\s+)?(?:long\s+long|long|int|int64_t|int32_t|ll)\s+([A-Za-z_]\w*)\s*=\s*([^;]+);",
        no_comments,
    ):
        parsed = _parse_cpp_int_expr(m.group(2), constants)
        if parsed is not None:
            constants[m.group(1)] = parsed
    for m in re.finditer(r"#\s*define\s+([A-Za-z_]\w*)\s+([^\n]+)", no_comments):
        parsed = _parse_cpp_int_expr(m.group(2), constants)
        if parsed is not None:
            constants[m.group(1)] = parsed

    extracted: list[dict[str, Any]] = []
    # 1. Scalar readers: inf.readInt(lo, hi, "var"), inf.readLong(...), inf.readUnsignedLong(...)
    for m in re.finditer(r"\binf\.read(?:Int|Long|UnsignedLong)\s*\(", no_comments):
        args = _split_call_args(no_comments, m.end() - 1)
        if not args or len(args) < 2:
            continue
        lo = _parse_cpp_int_expr(args[0], constants)
        hi = _parse_cpp_int_expr(args[1], constants)
        lo_expr = _clean_symbolic_cpp_bound(args[0], constants) if lo is None else None
        hi_expr = _clean_symbolic_cpp_bound(args[1], constants) if hi is None else None
        var: str | None = None
        if len(args) >= 3:
            m_var = re.fullmatch(r'"([^"]*)"', args[2].strip())
            if m_var:
                var = m_var.group(1).strip() or None
        if lo is not None or hi is not None or lo_expr is not None or hi_expr is not None:
            entry: dict[str, Any] = {"var": var, "min": lo, "max": hi, "source": "read_scalar"}
            if lo_expr is not None:
                entry["min_expr"] = lo_expr
            if hi_expr is not None:
                entry["max_expr"] = hi_expr
            extracted.append(entry)

    # 2. Array readers: inf.readInts(n, lo, hi, "a"), inf.readLongs(n, lo, hi, "a")
    for m in re.finditer(r"\binf\.read(?:Ints|Longs|UnsignedLongs)\s*\(", no_comments):
        args = _split_call_args(no_comments, m.end() - 1)
        if not args or len(args) < 3:
            continue
        lo = _parse_cpp_int_expr(args[1], constants)
        hi = _parse_cpp_int_expr(args[2], constants)
        lo_expr = _clean_symbolic_cpp_bound(args[1], constants) if lo is None else None
        hi_expr = _clean_symbolic_cpp_bound(args[2], constants) if hi is None else None
        var = None
        if len(args) >= 4:
            m_var = re.fullmatch(r'"([^"]*)"', args[3].strip())
            if m_var:
                var = m_var.group(1).strip() or None
        if lo is not None or hi is not None or lo_expr is not None or hi_expr is not None:
            entry_arr: dict[str, Any] = {"var": var, "min": lo, "max": hi, "source": "read_array"}
            if lo_expr is not None:
                entry_arr["min_expr"] = lo_expr
            if hi_expr is not None:
                entry_arr["max_expr"] = hi_expr
            extracted.append(entry_arr)

    # 3. ensuref / ensure range & sum invariants (e.g. ensuref(1 <= sum_n && sum_n <= 200000, ...))
    for m in re.finditer(r"\bensuref?\s*\(", no_comments):
        args = _split_call_args(no_comments, m.end() - 1)
        if not args:
            continue
        cond = args[0]
        for clause in re.split(r"&&", cond):
            clause = _strip_outer_parens(clause)
            m_le = re.fullmatch(r"([A-Za-z_]\w*)\s*(<=|<)\s*(.+)", clause)
            if m_le:
                bound = _parse_cpp_int_expr(m_le.group(3), constants)
                if bound is not None:
                    hi_val = bound if m_le.group(2) == "<=" else bound - 1
                    extracted.append({"var": m_le.group(1), "min": None, "max": hi_val, "source": "ensure"})
                    continue
                sym = _clean_symbolic_cpp_bound(m_le.group(3), constants)
                if sym is not None:
                    sym_hi = sym if m_le.group(2) == "<=" else f"({sym}) - 1"
                    extracted.append({"var": m_le.group(1), "min": None, "max": None, "max_expr": sym_hi, "source": "ensure"})
                    continue
            m_ge = re.fullmatch(r"([A-Za-z_]\w*)\s*(>=|>)\s*(.+)", clause)
            if m_ge:
                bound = _parse_cpp_int_expr(m_ge.group(3), constants)
                if bound is not None:
                    lo_val = bound if m_ge.group(2) == ">=" else bound + 1
                    extracted.append({"var": m_ge.group(1), "min": lo_val, "max": None, "source": "ensure"})
                    continue
                sym = _clean_symbolic_cpp_bound(m_ge.group(3), constants)
                if sym is not None:
                    sym_lo = sym if m_ge.group(2) == ">=" else f"({sym}) + 1"
                    extracted.append({"var": m_ge.group(1), "min": None, "max": None, "min_expr": sym_lo, "source": "ensure"})
                    continue
            m_rev_le = re.fullmatch(r"(.+?)\s*(<=|<)\s*([A-Za-z_]\w*)", clause)
            if m_rev_le:
                bound = _parse_cpp_int_expr(m_rev_le.group(1), constants)
                if bound is not None:
                    lo_val = bound if m_rev_le.group(2) == "<=" else bound + 1
                    extracted.append({"var": m_rev_le.group(3), "min": lo_val, "max": None, "source": "ensure"})
                    continue
                sym = _clean_symbolic_cpp_bound(m_rev_le.group(1), constants)
                if sym is not None:
                    sym_lo = sym if m_rev_le.group(2) == "<=" else f"({sym}) + 1"
                    extracted.append({"var": m_rev_le.group(3), "min": None, "max": None, "min_expr": sym_lo, "source": "ensure"})
                    continue
            m_rev_ge = re.fullmatch(r"(.+?)\s*(>=|>)\s*([A-Za-z_]\w*)", clause)
            if m_rev_ge:
                bound = _parse_cpp_int_expr(m_rev_ge.group(1), constants)
                if bound is not None:
                    hi_val = bound if m_rev_ge.group(2) == ">=" else bound - 1
                    extracted.append({"var": m_rev_ge.group(3), "min": None, "max": hi_val, "source": "ensure"})
                    continue
                sym = _clean_symbolic_cpp_bound(m_rev_ge.group(1), constants)
                if sym is not None:
                    sym_hi = sym if m_rev_ge.group(2) == ">=" else f"({sym}) - 1"
                    extracted.append({"var": m_rev_ge.group(3), "min": None, "max": None, "max_expr": sym_hi, "source": "ensure"})
    return extracted


_CHINESE_ORDINALS: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _strip_code_and_normalize_math(content: str) -> str:
    text = re.sub(r"(?s)```.*?```", " ", content)
    text = re.sub(r"(?s)~~~.*?~~~", " ", text)
    text = re.sub(r"(?<=\d)\\[,;:](?=\d)", "", text)
    text = re.sub(r"\\[,;:]", " ", text)
    text = re.sub(r"\\(?:left|right|mathrm|text|mathbf|mathcal)\b", " ", text)
    text = text.replace(r"\leq", "<=").replace(r"\le", "<=").replace("≤", "<=")
    text = text.replace(r"\geq", ">=").replace(r"\ge", ">=").replace("≥", ">=")
    text = text.replace("$", " ")
    return text


def _parse_simple_math_bound_expr(expr: str) -> int | None:
    """Parse common statement numeric bound expressions like ``2\\cdot 10^5``, ``2^{32}``, ``10^9 + 7``."""
    s = " ".join(expr.strip().split()).strip("()[]{}")
    if not s:
        return None
    m_scale = re.fullmatch(
        r"([+-]?\d{1,12}(?:\.\d{1,6})?)\s*(?:\\times|\\cdot|\*)\s*10\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        s,
    )
    if m_scale:
        exp = int(m_scale.group(2))
        if exp <= 18:
            try:
                val = float(m_scale.group(1)) * (10**exp)
                if math.isfinite(val):
                    base_val = int(round(val))
                    if m_scale.group(3) and m_scale.group(4):
                        d = int(m_scale.group(4))
                        base_val = base_val + d if m_scale.group(3) == "+" else base_val - d
                    return base_val
            except (ValueError, OverflowError):
                return None
    m_pow10 = re.fullmatch(
        r"([+-])?\s*10\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        s,
    )
    if m_pow10:
        exp = int(m_pow10.group(2))
        if exp <= 18:
            pow10_val = int(10**exp)
            base_pow10 = -pow10_val if m_pow10.group(1) == "-" else pow10_val
            if m_pow10.group(3) and m_pow10.group(4):
                d = int(m_pow10.group(4))
                base_pow10 = base_pow10 + d if m_pow10.group(3) == "+" else base_pow10 - d
            return base_pow10
    m_pow2 = re.fullmatch(
        r"([+-])?\s*2\s*\^\s*\{?\s*(\d{1,2})\s*\}?(?:\s*([+-])\s*(\d{1,6}))?",
        s,
    )
    if m_pow2:
        exp = int(m_pow2.group(2))
        if exp <= 62:
            pow2_val = 1 << exp
            base_pow2 = -pow2_val if m_pow2.group(1) == "-" else pow2_val
            if m_pow2.group(3) and m_pow2.group(4):
                d = int(m_pow2.group(4))
                base_pow2 = base_pow2 + d if m_pow2.group(3) == "+" else base_pow2 - d
            return base_pow2
    m_sci = re.fullmatch(r"([+-]?\d{1,12}(?:\.\d{1,6})?)[eE]\+?(\d{1,2})", s)
    if m_sci:
        exp = int(m_sci.group(2))
        if exp <= 18:
            try:
                val = float(m_sci.group(1)) * (10**exp)
                if math.isfinite(val):
                    return int(round(val))
            except (ValueError, OverflowError):
                return None
    cleaned = s.replace(",", "")
    if re.fullmatch(r"[+-]?\d{1,19}", cleaned):
        return int(cleaned)
    return None


def _strip_sample_explanation_lines(text: str) -> str:
    """Exclude sample explanation lines when checking variable constraints."""
    return "\n".join(
        ln
        for ln in text.splitlines()
        if not re.search(
            r"第[ \t]*[一二两三四五六七八九十\d]+[ \t]*个?[ \t]*(?:组)?样例|样例[ \t]*#?\d|Sample[ \t]*#?\d",
            ln,
            re.IGNORECASE,
        )
    )


def _extract_statement_var_bounds(content: str) -> dict[str, dict[str, int]]:
    """Extract per-variable numeric ``min`` / ``max`` integer bounds from statement inequalities."""
    norm = _strip_sample_explanation_lines(_strip_code_and_normalize_math(content))
    # Remove LaTeX braces around single variables like {n}
    norm = re.sub(r"\{([A-Za-z][A-Za-z0-9_]*)\}", r"\1", norm)
    expr_pat = (
        r"(?:[+-]?\s*(?:\d{1,12}(?:\.\d{1,6})?\s*(?:\\times|\\cdot|\*)\s*)?(?:10|2)\s*\^\s*\{?\s*\d{1,2}\s*\}?(?:\s*[+-]\s*\d{1,6})?"
        r"|[+-]?\d[\d,]*(?:[eE]\+?\d{1,2})?)"
    )
    var_list_pat = r"[A-Za-z][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z][A-Za-z0-9_]*)*"
    bare_var_list_pat = rf"(?:{var_list_pat})(?!\s*[(*+\-/^])"
    term_pat = rf"(?:{expr_pat}|{bare_var_list_pat})"

    out: dict[str, dict[str, int]] = {}

    def _merge(var_str: str, lo: int | None, hi: int | None) -> None:
        key = var_str.strip().lower()
        if not key:
            return
        cur = out.setdefault(key, {})
        if lo is not None:
            # Across subtasks / clauses, overall valid domain is union [min(lo), max(hi)]
            cur["min"] = lo if "min" not in cur else min(cur["min"], lo)
        if hi is not None:
            cur["max"] = hi if "max" not in cur else max(cur["max"], hi)

    def _parse_chain(op_pat: str, *, strict_op: str, descending: bool) -> None:
        chain_re = re.compile(rf"({term_pat})(\s*(?:{op_pat})\s*{term_pat})+")
        step_re = re.compile(rf"\s*({op_pat})\s*({term_pat})")
        for m in chain_re.finditer(norm):
            full = m.group(0)
            m_first = re.match(rf"^\s*({term_pat})", full)
            if not m_first:
                continue
            terms: list[str] = [m_first.group(1).strip()]
            ops: list[str] = []
            pos = m_first.end()
            while pos < len(full):
                m_step = step_re.match(full, pos)
                if not m_step:
                    break
                ops.append(m_step.group(1))
                terms.append(m_step.group(2).strip())
                pos = m_step.end()
            if len(terms) < 2:
                continue
            if descending:
                terms.reverse()
                ops.reverse()
            parsed_nums = [_parse_simple_math_bound_expr(t) for t in terms]
            running_lo: int | None = None
            for idx, term in enumerate(terms):
                num_here = parsed_nums[idx]
                if num_here is not None:
                    running_lo = num_here
                elif running_lo is not None and idx > 0:
                    eff_lo = running_lo + 1 if ops[idx - 1] == strict_op else running_lo
                    running_lo = eff_lo
                    if re.fullmatch(var_list_pat, term):
                        for v in re.split(r"\s*,\s*", term):
                            _merge(v, eff_lo, None)

            running_hi: int | None = None
            for idx in range(len(terms) - 1, -1, -1):
                term = terms[idx]
                num_here = parsed_nums[idx]
                if num_here is not None:
                    running_hi = num_here
                elif running_hi is not None and idx < len(terms) - 1:
                    eff_hi = running_hi - 1 if ops[idx] == strict_op else running_hi
                    running_hi = eff_hi
                    if re.fullmatch(var_list_pat, term):
                        for v in re.split(r"\s*,\s*", term):
                            _merge(v, None, eff_hi)

    _parse_chain(r"<=|<", strict_op="<", descending=False)
    _parse_chain(r">=|>", strict_op=">", descending=True)

    return out


def _extract_statement_declared_input_vars_and_unbounded(content: str) -> dict[str, Any]:
    """Identify declared scalar input variables in Input section and check if each has a stated range."""
    stripped_raw = re.sub(r"(?s)```.*?```", " ", content)
    stripped_raw = re.sub(r"(?s)~~~.*?~~~", " ", stripped_raw)
    lines = stripped_raw.splitlines()

    # Extract Input section (supporting `## Input`, `### Input`, `## 输入格式`, `## 输入描述`)
    input_lines: list[str] = []
    in_input = False
    input_heading_level = 0
    has_input_heading = False
    has_output_heading = False
    for ln in lines:
        m_h = re.match(r"^(#{1,4})\s+(.+?)\s*$", ln)
        if m_h:
            lvl = len(m_h.group(1))
            htitle = m_h.group(2).strip().lower()
            if re.search(r"^(?:input|输入(?:格式|描述)?)\b", htitle):
                has_input_heading = True
                in_input = True
                input_heading_level = lvl
                continue
            if re.search(r"^(?:output|输出(?:格式|描述)?)\b", htitle):
                has_output_heading = True
                if in_input:
                    in_input = False
                continue
            if in_input and lvl <= input_heading_level:
                in_input = False
                continue
        if in_input:
            input_lines.append(ln)

    is_structured = has_input_heading and has_output_heading
    declared_vars: list[str] = []
    first_line_vars: list[str] = []
    seen_vars: set[str] = set()
    ignored_tokens = frozenset(
        {
            "e", "i", "j", "t_c", "id", "op", "ok", "no", "yes", "mod",
            "ms", "mb", "mib", "gb", "gib", "kb", "s_i", "a_i",
        }
    )

    # Match declaration clauses including adjacent math spans `$n$、$k$` or comma-separated `$n, k, p, q$`
    decl_pat = re.compile(
        r"(?:正整数|非负整数|自然数|整数|实数|数字|integers?|positive\s+integers?|numbers?|给定|输入|包含)\s*[:：]?\s*"
        r"((?:\$[^$\n]{1,48}\$(?:\s*(?:,|，|、|and|和|与)\s*)?)+)",
        re.IGNORECASE,
    )

    def _collect_vars_from_line(text: str, target_list: list[str], target_seen: set[str]) -> None:
        for m in decl_pat.finditer(text):
            chunk = m.group(1)
            for m_dollar in re.finditer(r"\$([^$\n]{1,48})\$", chunk):
                inner = m_dollar.group(1)
                if any(sym in inner for sym in ("=", "<", ">", r"\le", r"\ge", "_", "[", "{", "?", "!")):
                    continue
                for tok in re.split(r"[\s,，]+|and", inner):
                    cand = tok.strip()
                    if (
                        cand
                        and re.fullmatch(r"[A-Za-z][A-Za-z0-9]?", cand)
                        and cand.lower() not in ignored_tokens
                        and cand not in target_seen
                    ):
                        target_seen.add(cand)
                        target_list.append(cand)

    if input_lines:
        first_seen: set[str] = set()
        for ln in input_lines:
            if not ln.strip():
                continue
            if not first_line_vars:
                _collect_vars_from_line(ln, first_line_vars, first_seen)
            _collect_vars_from_line(ln, declared_vars, seen_vars)

    var_bounds = _extract_statement_var_bounds(content)
    norm_full = _strip_sample_explanation_lines(_strip_code_and_normalize_math(content))
    unbounded: list[str] = []
    for var in declared_vars:
        vb = var_bounds.get(var.lower(), {})
        if "max" in vb:
            continue
        esc = re.escape(var)
        # Require an explicit upper bound or discrete value-set membership (including comma-separated `1 <= u, v <= n`)
        has_upper_or_set_bound = bool(
            re.search(
                rf"\b{esc}(?:\s*,\s*[A-Za-z][A-Za-z0-9_]*)*\s*(?:<=|<|\\in|∈)\s*[^{{,\n。.]|"
                rf"[A-Za-z0-9}}]\s*(?:>=|>)\s*(?:[A-Za-z][A-Za-z0-9_]*\s*,\s*)*{esc}\b|"
                rf"\b{esc}\b[^\n。.]{{0,24}}(?:不超过|至多|范围|at most)",
                norm_full,
            )
        )
        if not has_upper_or_set_bound:
            unbounded.append(var)

    return {
        "is_structured_statement": is_structured,
        "declared_input_vars": declared_vars,
        "first_line_input_vars": first_line_vars,
        "statement_var_bounds": var_bounds,
        "unbounded_input_vars": unbounded,
    }


def _inspect_statement_samples(content: str, problem_path: Path) -> dict[str, Any]:
    """Check Markdown sample code blocks, prose ordinal references, and disk sample count."""
    lines = content.splitlines()
    sample_blocks = 0
    in_sample_section = False
    in_fence = False
    fence_marker = ""

    for raw_ln in lines:
        ln = raw_ln.strip()
        m_fence = re.match(r"^(```+|~~~+)", ln)
        if m_fence:
            marker = m_fence.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_marker = marker
                if in_sample_section:
                    sample_blocks += 1
            elif marker == fence_marker:
                in_fence = False
                fence_marker = ""
            continue
        if in_fence:
            continue
        m_h = re.match(r"^(#{1,4})\s+(.+?)\s*$", ln)
        if m_h:
            lvl = len(m_h.group(1))
            htitle = m_h.group(2).strip()
            if re.search(r"^(?:提示|说明|数据范围|notes?|explanation)\b", htitle, re.IGNORECASE):
                in_sample_section = False
            elif re.search(
                r"(?:样例|示例|sample|example|输入\s*#\d+|输出\s*#\d+|样例输入|样例输出)",
                htitle,
                re.IGNORECASE,
            ):
                in_sample_section = True
            elif in_sample_section and re.fullmatch(r"(?:输入|输出|input|output)", htitle, re.IGNORECASE):
                in_sample_section = True
            elif lvl <= 2:
                in_sample_section = False
        elif ln and re.match(
            r"^(?:\*{2}|【)(?:样例|示例|输入[ \t]*#?\d*|输出[ \t]*#?\d*|sample|example)",
            ln,
            re.IGNORECASE,
        ):
            in_sample_section = True
        elif ln and in_sample_section and re.match(r"^【?(?:提示|说明|数据范围|Notes?|Explanation)", ln, re.IGNORECASE):
            in_sample_section = False

    sample_pairs = sample_blocks // 2 if sample_blocks >= 2 else 0

    # Check prose ordinal sample references (outside code blocks, horizontal whitespace only)
    prose = re.sub(r"(?s)```.*?```", " ", content)
    prose = re.sub(r"(?s)~~~.*?~~~", " ", prose)
    referenced_max = 0
    for m in re.finditer(r"第[ \t]*([一二两三四五六七八九十\d]+)[ \t]*个?[ \t]*(?:组)?样例", prose):
        tok = m.group(1)
        val = int(tok) if tok.isdigit() else _CHINESE_ORDINALS.get(tok, 0)
        referenced_max = max(referenced_max, val)
    for m in re.finditer(r"(?:样例|Sample)[ \t]*#?[ \t]*(\d{1,2})\b", prose, re.IGNORECASE):
        referenced_max = max(referenced_max, int(m.group(1)))

    # Count on-disk sample files in data/sample or tests/sample*
    disk_sample_count = 0
    sample_dir = safe_resolve_under_root(str(problem_path), "data/sample")
    if sample_dir is not None and Path(sample_dir).is_dir():
        try:
            disk_sample_count = len(
                [
                    p
                    for p in Path(sample_dir).iterdir()
                    if p.is_file() and not p.is_symlink() and p.suffix == ".in"
                ]
            )
        except OSError:
            disk_sample_count = 0
    else:
        tests_dir = safe_resolve_under_root(str(problem_path), "tests")
        if tests_dir is not None and Path(tests_dir).is_dir():
            try:
                disk_sample_count = len(
                    [
                        p
                        for p in Path(tests_dir).iterdir()
                        if p.is_file() and not p.is_symlink() and p.suffix == ".in" and "sample" in p.name.lower()
                    ]
                )
            except OSError:
                disk_sample_count = 0

    return {
        "sample_block_count": sample_blocks,
        "sample_block_pairs": sample_pairs,
        "sample_referenced_count": referenced_max,
        "sample_disk_count": disk_sample_count,
    }


def _audit_protocol_boundary_consistency(
    statement_content: str,
    judge_path: Path | None,
) -> dict[str, Any]:
    """Cross-check statement protocol query parameter bounds against judge-enforced limits."""
    if judge_path is None or not judge_path.is_file():
        return {"executed": False, "passed": True, "mismatches": []}
    try:
        judge_src = judge_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"executed": False, "passed": True, "mismatches": []}

    # 1. Extract statement bounds strictly scoped to protocol lines & explicit interval notation
    #    (prevents unrelated Input section variables like `T` from colliding with judge var `t`)
    proto_lines = [
        ln
        for ln in statement_content.splitlines()
        if re.search(r"(\?\s*[a-zA-Z]|!\s*[a-zA-Z]|询问|提问|交互|query|取值范围)", ln, re.IGNORECASE)
    ]
    stmt_proto_bounds: dict[str, dict[str, int]] = (
        _extract_statement_var_bounds("\n".join(proto_lines)) if proto_lines else {}
    )
    proto_exact_vars = {
        tok
        for ln in proto_lines
        for tok in re.findall(r"\b[A-Za-z][A-Za-z0-9_]*\b", _strip_code_and_normalize_math(ln))
    }
    norm_stmt = _strip_code_and_normalize_math(statement_content)
    for m_rng in re.finditer(
        r"(?:\?\s*([A-Za-z]\w*)[^\n]{0,40}|([A-Za-z]\w*)[^\n]{0,30}(?:范围|interval)[^\n]{0,20})"
        r"\[\s*(-?[\d\^{}]+)\s*,\s*([0-9\^\\cdot\*eE+\-{}\s]+)\s*([)\]])",
        norm_stmt,
    ):
        var_name = (m_rng.group(1) or m_rng.group(2) or "").strip()
        var_key = var_name.lower()
        lo_v = _parse_simple_math_bound_expr(m_rng.group(3))
        hi_v = _parse_simple_math_bound_expr(m_rng.group(4))
        if var_key and lo_v is not None and hi_v is not None:
            if m_rng.group(5) == ")":
                hi_v -= 1
            stmt_proto_bounds[var_key] = {"min": lo_v, "max": hi_v}
            proto_exact_vars.add(var_name)

    if not stmt_proto_bounds:
        stmt_proto_bounds = _extract_statement_var_bounds(statement_content)
    else:
        stmt_bounds_all = _extract_statement_var_bounds(statement_content)
        for v_exact in proto_exact_vars:
            vk = v_exact.lower()
            if vk not in stmt_proto_bounds and vk in stmt_bounds_all:
                stmt_proto_bounds[vk] = stmt_bounds_all[vk]

    # 2. Extract judge-enforced variable bounds from C++ lines with line numbers
    judge_limits: dict[str, dict[str, Any]] = {}
    in_block = False
    for lineno, raw_line in enumerate(judge_src.splitlines(), start=1):
        # Strip inline/block comments conservatively per line
        line = raw_line
        if in_block:
            end_b = line.find("*/")
            if end_b == -1:
                continue
            line = line[end_b + 2 :]
            in_block = False
        if "/*" in line:
            s_b = line.find("/*")
            e_b = line.find("*/", s_b + 2)
            if e_b == -1:
                line = line[:s_b]
                in_block = True
            else:
                line = line[:s_b] + line[e_b + 2 :]
        if "//" in line:
            line = line[: line.find("//")]
        line = line.strip()
        if not line:
            continue

        # Pattern A: `if (x < 1 || x > 4) bad();` or `if (x > 4 || x < 1) ...`
        m_or = re.search(
            r"\bif\s*\(\s*([A-Za-z_]\w*)\s*(<=?|<|>=?|>)\s*([+-]?\d+(?:[uUlL]*)|0x[0-9A-Fa-f]+)\s*\|\|\s*\1\s*(<=?|<|>=?|>)\s*([+-]?\d+(?:[uUlL]*)|0x[0-9A-Fa-f]+)\s*\)",
            line,
        )
        if m_or:
            v_key = m_or.group(1).lower()
            ops = ((m_or.group(2), m_or.group(3)), (m_or.group(4), m_or.group(5)))
            j_lo: int | None = None
            j_hi: int | None = None
            for op, tok in ops:
                val = _parse_cpp_int_expr(tok, {})
                if val is None:
                    continue
                if op == "<":
                    j_lo = val
                elif op == "<=":
                    j_lo = val + 1
                elif op == ">":
                    j_hi = val
                elif op == ">=":
                    j_hi = val - 1
            if j_lo is not None or j_hi is not None:
                entry = judge_limits.setdefault(v_key, {"file": judge_path.name, "line": lineno})
                if j_lo is not None:
                    entry["min"] = j_lo
                if j_hi is not None:
                    entry["max"] = j_hi
                entry["line"] = lineno

        # Pattern B: testlib `ouf.readInt(lo, hi, "x")` / `ouf.readLong(lo, hi, "x")`
        m_ouf = re.search(
            r'\bouf\.read(?:Int|Long|UnsignedLong)\s*\(\s*([^,]+)\s*,\s*([^,]+)\s*,\s*"([^"]+)"\s*\)',
            line,
        )
        if m_ouf:
            lo_v = _parse_cpp_int_expr(m_ouf.group(1), {})
            hi_v = _parse_cpp_int_expr(m_ouf.group(2), {})
            v_key = m_ouf.group(3).strip().lower()
            if v_key and (lo_v is not None or hi_v is not None):
                entry = judge_limits.setdefault(v_key, {"file": judge_path.name, "line": lineno})
                if lo_v is not None:
                    entry["min"] = lo_v
                if hi_v is not None:
                    entry["max"] = hi_v
                entry["line"] = lineno

        # Pattern C: `ensuref(x >= lo && x <= hi, ...)`
        m_ens = re.search(
            r"\bensuref?\s*\(\s*([A-Za-z_]\w*)\s*(>=|>)\s*([^&]+?)\s*&&\s*\1\s*(<=|<)\s*([^,)]+)",
            line,
        )
        if m_ens:
            v_key = m_ens.group(1).lower()
            lo_v = _parse_cpp_int_expr(m_ens.group(3), {})
            hi_v = _parse_cpp_int_expr(m_ens.group(5), {})
            if lo_v is not None and m_ens.group(2) == ">":
                lo_v += 1
            if hi_v is not None and m_ens.group(4) == "<":
                hi_v -= 1
            if lo_v is not None or hi_v is not None:
                entry = judge_limits.setdefault(v_key, {"file": judge_path.name, "line": lineno})
                if lo_v is not None:
                    entry["min"] = lo_v
                if hi_v is not None:
                    entry["max"] = hi_v
                entry["line"] = lineno

    mismatches: list[dict[str, Any]] = []
    probes_checked: list[dict[str, Any]] = []
    for var_key, j_info in judge_limits.items():
        if var_key not in stmt_proto_bounds:
            continue
        sb = stmt_proto_bounds[var_key]
        s_lo = sb.get("min")
        s_hi = sb.get("max")
        j_lo = j_info.get("min")
        j_hi = j_info.get("max")
        if s_lo is None or s_hi is None:
            continue
        probes = sorted({s_lo, min(s_lo + 1, s_hi), s_hi})
        rejected: list[int] = []
        for pv in probes:
            if (j_lo is not None and pv < j_lo) or (j_hi is not None and pv > j_hi):
                rejected.append(pv)
        narrower_lower = j_lo is not None and j_lo > s_lo
        narrower_upper = j_hi is not None and j_hi < s_hi
        probes_checked.append(
            {
                "var": var_key,
                "statement_range": [s_lo, s_hi],
                "judge_range": [j_lo, j_hi],
                "probes": probes,
                "rejected_probes": rejected,
            }
        )
        if narrower_lower or narrower_upper or rejected:
            mismatches.append(
                {
                    "var": var_key,
                    "statement_range": [s_lo, s_hi],
                    "judge_range": [j_lo, j_hi],
                    "rejected_probes": rejected,
                    "judge_file": j_info["file"],
                    "judge_line": j_info["line"],
                    "reason": (
                        f"protocol parameter '{var_key}' conflict: statement allows [{s_lo}, {s_hi}] "
                        f"but {j_info['file']}:{j_info['line']} enforces [{j_lo}, {j_hi}] "
                        f"(rejects legal probes {rejected})"
                    ),
                }
            )

    return {
        "executed": bool(judge_limits and stmt_proto_bounds),
        "passed": len(mismatches) == 0,
        "judge_file": judge_path.name,
        "probes_checked": probes_checked,
        "mismatches": mismatches,
    }


def _collect_constraint_entry_ints(value: Any) -> list[int]:
    """Extract numeric bounds declared in a single manifest.constraints entry."""
    nums: list[int] = []
    if isinstance(value, bool):
        return nums
    if isinstance(value, int):
        nums.append(value)
    elif isinstance(value, float):
        if abs(value - round(value)) < 1e-6:
            nums.append(int(round(value)))
    elif isinstance(value, str):
        nums.extend(sorted(_extract_statement_numeric_bounds(value)))
    elif isinstance(value, dict):
        for k in ("min", "max", "lower", "upper"):
            if k in value:
                nums.extend(_collect_constraint_entry_ints(value[k]))
    elif isinstance(value, list):
        for item in value:
            nums.extend(_collect_constraint_entry_ints(item))
    return nums


def _rel_posix(problem_path: Path, raw: str | Path | None) -> str | None:
    if raw is None:
        return None
    p = Path(raw)
    try:
        return p.resolve().relative_to(problem_path.resolve()).as_posix()
    except ValueError:
        return p.as_posix()



class _AuditConstraintsMixin(_AuditDiscoveryMixin):
    """Statement/validator bound extraction and consistency checks."""

    def _statement_consistency(
        self, problem_path: Path, manifest: AutoCodeManifest, tests_manifest: dict
    ) -> dict[str, object]:
        statement_path = self._safe_file(problem_path, manifest.statement_path)
        tutorial_path = self._safe_file(problem_path, manifest.tutorial_path)
        if statement_path is None:
            return {
                "passed": False,
                "needs_human_review": False,
                "message": "statement file missing",
                "review_reason": "",
            }
        content = statement_path.read_text(encoding="utf-8", errors="replace")
        stmt_bounds = _extract_statement_numeric_bounds(content)

        missing_terms: list[str] = []
        for key, val in manifest.constraints.items():
            if not key:
                continue
            entry_ints = _collect_constraint_entry_ints(val)
            if entry_ints:
                upper = max(entry_ints)
                if upper not in stmt_bounds:
                    missing_terms.append(f"{key} (expected bound {upper})")
            elif key not in content:
                missing_terms.append(key)

        val_path = self._find_validator_source(problem_path, standalone=True)
        val_bounds = _extract_validator_bounds(val_path) if val_path is not None else []
        manifest_nums = set(extract_constraint_numbers(manifest.constraints))

        def _parse_manifest_bound_int(raw_v: Any) -> int | None:
            if isinstance(raw_v, bool) or raw_v is None:
                return None
            if isinstance(raw_v, int):
                return raw_v
            if isinstance(raw_v, float):
                if math.isfinite(raw_v) and abs(raw_v - round(raw_v)) < 1e-6:
                    return int(round(raw_v))
                return None
            if isinstance(raw_v, str):
                parsed = _parse_cpp_int_expr(raw_v, {})
                if parsed is not None:
                    return parsed
                nums = sorted(_extract_statement_numeric_bounds(raw_v))
                return nums[-1] if nums else None
            return None

        # Build named constraint map (min, max) by key and aliases for exact variable cross-check
        named_constraints: dict[str, tuple[int | None, int | None]] = {}
        for key, val in manifest.constraints.items():
            if not isinstance(key, str) or not key.strip():
                continue
            lo_c: int | None = None
            hi_c: int | None = None
            aliases: list[str] = [key.strip().lower()]
            if isinstance(val, dict):
                lo_c = _parse_manifest_bound_int(val.get("min", val.get("lower")))
                hi_c = _parse_manifest_bound_int(val.get("max", val.get("upper")))
                raw_aliases = val.get("aliases")
                if isinstance(raw_aliases, list):
                    for a in raw_aliases:
                        if isinstance(a, str) and a.strip():
                            aliases.append(a.strip().lower())
            else:
                parsed_scalar = _parse_manifest_bound_int(val)
                if parsed_scalar is not None:
                    hi_c = parsed_scalar
                    if key.lower().endswith("_max") and len(key) > 4:
                        aliases.append(key[:-4].lower())
            for alias in aliases:
                named_constraints[alias] = (lo_c, hi_c)

        validator_bound_mismatches: list[dict[str, Any]] = []
        for item in val_bounds:
            lo = item.get("min")
            hi = item.get("max")
            var_raw = item.get("var")
            var_key = str(var_raw).strip().lower() if isinstance(var_raw, str) and var_raw.strip() else None
            mismatched_reason: str | None = None

            if var_key and var_key in named_constraints:
                exp_lo, exp_hi = named_constraints[var_key]
                if exp_hi is not None and isinstance(hi, int) and hi != exp_hi:
                    mismatched_reason = f"validator max={hi} != manifest {var_key}.max={exp_hi}"
                elif exp_lo is not None and isinstance(lo, int) and lo != exp_lo:
                    mismatched_reason = f"validator min={lo} != manifest {var_key}.min={exp_lo}"

            if mismatched_reason is None and isinstance(hi, int) and hi >= 10:
                if (
                    hi not in stmt_bounds
                    and (hi + 1) not in stmt_bounds
                    and (not manifest_nums or (hi not in manifest_nums and (hi + 1) not in manifest_nums))
                ):
                    mismatched_reason = f"validator max={hi} not matched in statement or manifest bounds"

            if mismatched_reason is not None:
                validator_bound_mismatches.append({**item, "reason": mismatched_reason})

        smt_report = audit_manifest_constraints(manifest, validator_bounds=val_bounds)
        header_path = self._safe_file(problem_path, "files/constraints.h")
        header_drift = (
            check_constraints_header_drift(header_path, manifest)
            if header_path is not None
            else None
        )
        smt_conflicts = list(smt_report.conflicts)
        has_header_drift = bool(header_drift is not None and header_drift.has_drift)

        has_samples_word = "样例" in content or "sample" in content.lower()
        sample_info = _inspect_statement_samples(content, problem_path)
        var_info = _extract_statement_declared_input_vars_and_unbounded(content)
        unbounded_input_vars: list[str] = list(var_info["unbounded_input_vars"])
        is_structured_statement = bool(var_info["is_structured_statement"])

        sample_block_count = int(sample_info["sample_block_count"])
        sample_block_pairs = int(sample_info["sample_block_pairs"])
        sample_ref_count = int(sample_info["sample_referenced_count"])
        sample_disk_count = int(sample_info["sample_disk_count"])

        sample_issues: list[str] = []
        sample_blocking = False
        if sample_block_count == 0 and (
            sample_disk_count > 0 or sample_ref_count > 0 or is_structured_statement
        ):
            sample_blocking = True
            sample_issues.append(
                f"statement body contains 0 sample code blocks (disk_samples={sample_disk_count}, referenced_samples={sample_ref_count})"
            )
        elif sample_ref_count > 0 and sample_block_pairs < sample_ref_count:
            sample_blocking = True
            sample_issues.append(
                f"statement references sample #{sample_ref_count} but body only provides {sample_block_pairs} sample code block pair(s)"
            )
        elif sample_block_pairs > 0 and sample_disk_count > 0 and sample_block_pairs != sample_disk_count:
            sample_issues.append(
                f"statement has {sample_block_pairs} sample code block pair(s) while disk sample directory has {sample_disk_count} sample(s)"
            )

        has_samples = bool(not sample_blocking and (sample_block_count >= 1 or has_samples_word))
        has_tests_manifest = bool(tests_manifest.get("tests"))
        tutorial_ready = tutorial_path is not None and len(
            tutorial_path.read_text(encoding="utf-8", errors="replace").strip()
        ) > 80

        limits_detail = self._infer_standalone_limits_detailed(
            problem_path,
            statement_path=_rel_posix(problem_path, statement_path),
        )
        missing_statement_limits: list[str] = list(limits_detail["missing_statement_limits"])

        evidence_ready = has_samples and tutorial_ready
        passed = (
            evidence_ready
            and not sample_blocking
            and not unbounded_input_vars
            and not validator_bound_mismatches
            and smt_report.passed
            and not has_header_drift
        )
        needs_human_review = bool(
            missing_terms
            or unbounded_input_vars
            or sample_issues
            or validator_bound_mismatches
            or not smt_report.passed
            or has_header_drift
            or not passed
        )

        mismatch_parts: list[str] = []
        for mismatch in validator_bound_mismatches:
            var_label = str(mismatch.get("var") or "<unnamed>")
            lo_val = mismatch.get("min")
            hi_val = mismatch.get("max")
            lo_txt = (
                str(lo_val) if isinstance(lo_val, int) and not isinstance(lo_val, bool) else "-inf"
            )
            hi_txt = (
                str(hi_val) if isinstance(hi_val, int) and not isinstance(hi_val, bool) else "+inf"
            )
            reason_txt = str(mismatch.get("reason") or "bound mismatch")
            mismatch_parts.append(f"{var_label} [{lo_txt}, {hi_txt}] ({reason_txt})")

        issue_parts: list[str] = []
        if sample_issues:
            issue_parts.extend(sample_issues)
        if not evidence_ready:
            issue_parts.append("statement samples or tutorial evidence is incomplete")
        if unbounded_input_vars:
            issue_parts.append(
                f"statement input variable(s) missing range bounds: {', '.join(unbounded_input_vars)}"
            )
        if mismatch_parts:
            mismatch_summary = f"validator bound mismatch(es): {'; '.join(mismatch_parts)}"
            if not manifest_nums and stmt_bounds:
                top_stmt = ", ".join(str(val) for val in sorted(stmt_bounds, reverse=True)[:5])
                mismatch_summary += f" [statement bounds: {top_stmt}]"
            issue_parts.append(mismatch_summary)
        if smt_conflicts:
            smt_summary = "; ".join(c.message for c in smt_conflicts)
            issue_parts.append(f"SMT constraint conflict(s): {smt_summary}")
        if header_drift is not None and header_drift.has_drift:
            issue_parts.append(f"constraints.h drift: {header_drift.summary}")

        review_parts = list(issue_parts)
        if missing_terms:
            review_parts.append(f"missing statement constraint terms: {', '.join(missing_terms)}")
        if missing_statement_limits and limits_detail["limits_source"] == "default_fallback":
            review_parts.append(
                f"missing explicit statement limits: {', '.join(missing_statement_limits)}"
            )

        message = "" if passed else "; ".join(review_parts if missing_terms else issue_parts)
        review_reason = "; ".join(review_parts) if needs_human_review else ""
        return {
            "passed": passed,
            "needs_human_review": needs_human_review,
            "message": message,
            "review_reason": review_reason,
            "has_samples": has_samples,
            "is_structured_statement": is_structured_statement,
            "sample_block_count": sample_block_count,
            "sample_block_pairs": sample_block_pairs,
            "sample_referenced_count": sample_ref_count,
            "sample_disk_count": sample_disk_count,
            "sample_issues": sample_issues,
            "declared_input_vars": var_info["declared_input_vars"],
            "first_line_input_vars": var_info["first_line_input_vars"],
            "unbounded_input_vars": unbounded_input_vars,
            "statement_var_bounds": var_info["statement_var_bounds"],
            "statement_has_time_limit": bool(limits_detail["statement_has_time_limit"]),
            "statement_has_memory_limit": bool(limits_detail["statement_has_memory_limit"]),
            "missing_statement_limits": missing_statement_limits,
            "limits_source": limits_detail["limits_source"],
            "tutorial_ready": tutorial_ready,
            "tests_manifest_present": has_tests_manifest,
            "constraint_terms_missing_from_statement": missing_terms,
            "statement_numeric_bounds": sorted(stmt_bounds)[:50],
            "validator_bounds_checked": len(val_bounds),
            "validator_bound_mismatches": validator_bound_mismatches,
            "smt_constraints": smt_report.to_dict(),
            "constraints_header_drift": (
                header_drift.to_dict()
                if header_drift is not None
                else {
                    "exists": False,
                    "has_drift": False,
                    "mismatches": [],
                    "missing_constants": [],
                    "parsed_constants": {},
                    "expected_constants": {},
                    "summary": "",
                }
            ),
        }
