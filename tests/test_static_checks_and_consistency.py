"""Regression tests for Issues #15 and #16 (static checks and statement consistency)."""

from __future__ import annotations

import hashlib
import os
import random
from pathlib import Path
from typing import Any

import pytest

from autocode_mcp.cli.report_format import format_audit_markdown, format_audit_summary
from autocode_mcp.runtime_store import set_section
from autocode_mcp.tools.audit import ProblemAuditTool
from autocode_mcp.tools.test_verify import ProblemVerifyTestsTool
from autocode_mcp.tools.verify_static_checks import _extract_effective_scale
from autocode_mcp.workflow import default_manifest, save_manifest


def _write_test_manifest_entries(
    tests_dir: Path,
    type3_texts: list[str],
    type4_texts: list[str],
    *,
    std_timings: dict[str, float] | None = None,
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    idx = 1
    for t_param, group, texts in (
        ("3", "limit", type3_texts),
        ("4", "limit", type4_texts),
    ):
        for body in texts:
            in_name = f"{idx:02d}.in"
            ans_name = f"{idx:02d}.ans"
            (tests_dir / in_name).write_text(body, encoding="utf-8")
            (tests_dir / ans_name).write_text("0\n", encoding="utf-8")
            sig = hashlib.md5(body.encode("utf-8")).hexdigest()
            entry: dict[str, Any] = {
                "index": idx,
                "in_file": in_name,
                "ans_file": ans_name,
                "type_param": t_param,
                "group": group,
                "signature": sig,
            }
            if std_timings and in_name in std_timings:
                entry["std_time_ms"] = std_timings[in_name]
            entries.append(entry)
            idx += 1
    manifest: dict[str, Any] = {"version": 1, "tests": entries}
    set_section(str(tests_dir.parent), "test_manifest", manifest)
    return manifest


def test_limit_semantics_rejects_homogeneous_random_clones_with_zero_md5_overlap(
    tmp_path: Path,
) -> None:
    """Two batches from the same random distribution must fail even when MD5 overlap is 0.0."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()

    def _gen_random_batch(seed_base: int, n: int = 200) -> list[str]:
        out: list[str] = []
        for offset in range(4):
            rng = random.Random(seed_base + offset)
            arr = " ".join(str(rng.randint(1, 10**9)) for _ in range(n))
            out.append(f"{n}\n{arr}\n")
        return out

    type3_texts = _gen_random_batch(1000)
    type4_texts = _gen_random_batch(2000)
    manifest = _write_test_manifest_entries(tests_dir, type3_texts, type4_texts)

    result = ProblemVerifyTestsTool()._check_limit_semantics(str(tests_dir), manifest)
    assert result["passed"] is False
    assert result["type3_count"] == 4
    assert result["type4_count"] == 4
    assert result["overlap_ratio"] == 0.0
    assert result["structural_divergence"] < result["divergence_threshold"]
    assert result["hint"]

    expected_dims = {
        "byte_size",
        "line_count",
        "token_count",
        "unique_token_ratio",
        "distinct_token_count",
        "numeric_ratio",
        "max_abs_int",
        "avg_tokens_per_line",
        "max_line_tokens",
        "adjacent_equal_ratio",
        "monotonic_step_ratio",
    }
    assert expected_dims.issubset(result["type3_profile"].keys())
    assert expected_dims.issubset(result["type4_profile"].keys())


def test_limit_semantics_rejects_slight_parameter_bump_random_clones(tmp_path: Path) -> None:
    """Slightly scaling n under the same random distribution must still fail limit_semantics."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()

    def _gen_batch(seed_base: int, n: int) -> list[str]:
        out: list[str] = []
        for offset in range(3):
            rng = random.Random(seed_base + offset)
            arr = " ".join(str(rng.randint(1, 10**9)) for _ in range(n))
            out.append(f"{n}\n{arr}\n")
        return out

    manifest = _write_test_manifest_entries(
        tests_dir,
        _gen_batch(300, 100),
        _gen_batch(400, 108),
    )
    result = ProblemVerifyTestsTool()._check_limit_semantics(str(tests_dir), manifest)
    assert result["passed"] is False
    assert result["overlap_ratio"] == 0.0
    assert result["structural_divergence"] < result["divergence_threshold"]


def test_limit_semantics_passes_for_distinct_worst_case_structures(tmp_path: Path) -> None:
    """Constant stress vs random distinct values AND chain tree vs random tree must pass."""
    # 1. Constant/uniform max stress vs distinct random permutation
    tdir1 = tmp_path / "p1" / "tests"
    tdir1.mkdir(parents=True)
    n = 200
    const_cases = [f"{n}\n" + " ".join(["1000000000"] * n) + "\n" for _ in range(2)]
    const_cases[1] = f"{n}\n" + " ".join(["999999999"] * n) + "\n"
    perm_cases: list[str] = []
    for seed in (11, 12):
        rng = random.Random(seed)
        vals = list(range(1, n + 1))
        rng.shuffle(vals)
        perm_cases.append(f"{n}\n" + " ".join(str(v) for v in vals) + "\n")
    m1 = _write_test_manifest_entries(tdir1, const_cases, perm_cases)

    res1 = ProblemVerifyTestsTool()._check_limit_semantics(str(tdir1), m1)
    assert res1["passed"] is True
    assert res1["structural_divergence"] >= 0.15
    assert res1["hint"] == ""
    assert res1["type3_profile"]["adjacent_equal_ratio"] > 0.9
    assert res1["type4_profile"]["unique_token_ratio"] > 0.9

    # 2. Same n, byte size, line count, token count: chain tree vs random tree
    tdir2 = tmp_path / "p2" / "tests"
    tdir2.mkdir(parents=True)
    chain_lines = [f"{i} {i + 1}" for i in range(1, n)]
    chain_cases = [f"{n}\n" + "\n".join(chain_lines) + "\n"]
    chain_cases.append(f"{n}\n" + "\n".join(reversed(chain_lines)) + "\n")

    rand_tree_cases: list[str] = []
    for seed in (21, 22):
        rng = random.Random(seed)
        perm = list(range(1, n + 1))
        rng.shuffle(perm)
        edges = []
        for idx in range(1, n):
            u = perm[rng.randrange(idx)]
            v = perm[idx]
            if rng.randint(0, 1):
                u, v = v, u
            edges.append(f"{u} {v}")
        rng.shuffle(edges)
        rand_tree_cases.append(f"{n}\n" + "\n".join(edges) + "\n")
    m2 = _write_test_manifest_entries(tdir2, chain_cases, rand_tree_cases)

    res2 = ProblemVerifyTestsTool()._check_limit_semantics(str(tdir2), m2)
    assert res2["passed"] is True
    assert res2["structural_divergence"] >= 0.15


def test_limit_semantics_std_timings_and_safe_path_containment(tmp_path: Path) -> None:
    """Incorporates optional std timings and rejects escaping symlink/traversal paths."""
    tests_dir = tmp_path / "p_time" / "tests"
    tests_dir.mkdir(parents=True)
    m = _write_test_manifest_entries(
        tests_dir,
        ["10\n1 2 3 4 5 6 7 8 9 10\n"],
        ["10\n10 9 8 7 6 5 4 3 2 1\n"],
        std_timings={"01.in": 2.0, "02.in": 480.0},
    )
    res = ProblemVerifyTestsTool()._check_limit_semantics(str(tests_dir), m)
    assert res["passed"] is True
    assert res["type3_profile"]["std_time_ms"] == pytest.approx(2.0)
    assert res["type4_profile"]["std_time_ms"] == pytest.approx(480.0)

    # Path traversal outside tests_dir must fail safely
    outside = tmp_path / "secret.in"
    outside.write_text("999\n", encoding="utf-8")
    bad_manifest = {
        "version": 1,
        "tests": [
            {"in_file": "01.in", "type_param": "3", "signature": "sig_a"},
            {"in_file": "../secret.in", "type_param": "4", "signature": "sig_b"},
        ],
    }
    res_bad = ProblemVerifyTestsTool()._check_limit_semantics(str(tests_dir), bad_manifest)
    assert res_bad["passed"] is False
    assert "../secret.in" in res_bad.get("unsafe_files", [])

    # Escaping symlink must also be rejected
    sym_path = tests_dir / "03.in"
    try:
        os.symlink(outside, sym_path)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    sym_manifest = {
        "version": 1,
        "tests": [
            {"in_file": "01.in", "type_param": "3", "signature": "sig_a"},
            {"in_file": "03.in", "type_param": "4", "signature": "sig_c"},
        ],
    }
    res_sym = ProblemVerifyTestsTool()._check_limit_semantics(str(tests_dir), sym_manifest)
    assert res_sym["passed"] is False
    assert "03.in" in res_sym.get("unsafe_files", [])


def test_extract_effective_scale_multitest_and_single_test_disambiguation() -> None:
    """Verify scale_token_index, multi_test, unambiguous heuristic, and single-test protection."""
    m_idx = default_manifest("Idx")
    m_idx.scale_token_index = 2
    assert _extract_effective_scale("1 9 200000\n", m_idx) == 200000

    m_multi = default_manifest("Multi")
    m_multi.multi_test = True
    assert _extract_effective_scale("1\n200000\n", m_multi) == 200000
    assert _extract_effective_scale("1\n200000\n1 2 3 4\n", m_multi) == 200000

    # Without manifest, unambiguous multi-test structure still resolves n instead of T
    big_body = " ".join(["1"] * 50)
    assert _extract_effective_scale(f"1\n200000\n{big_body}\n", None) == 200000
    assert _extract_effective_scale("3\n5\n1 2 3 4 5\n4\n1 2 3 4\n6\n1 2 3 4 5 6\n", None) == 5

    # Single-test n=1 with large value a[0]=10^9 and constraints n_max=100000 must stay n=1
    m_single = default_manifest("Single")
    m_single.multi_test = False
    m_single.constraints = {"n": {"min": 1, "max": 100000}}
    assert _extract_effective_scale("1\n1000000000\n", m_single) == 1

    # Single-test tree (n=5 followed by edges 1 2, 2 3, ...) must stay n=5
    assert _extract_effective_scale("5\n1 2\n2 3\n3 4\n4 5\n", None) == 5
    # Single-test array (n=5 followed by 5 elements) must stay n=5
    assert _extract_effective_scale("5\n10 20 30 40 50\n", None) == 5


def test_scale_distribution_multitest_avoids_tiny_and_uniform_collapse_fails(
    tmp_path: Path,
) -> None:
    """T=1, n=200000 is never bucketed as tiny; >=3 uniform n=1 cases fail unless constrained."""
    # 1. Single T=1, n=200000 test must land in large, never tiny (with AND without manifest)
    p_single = tmp_path / "mt_single"
    t_single = p_single / "tests"
    t_single.mkdir(parents=True)
    payload = "1\n200000\n" + " ".join(["7"] * 2000) + "\n"
    (t_single / "01.in").write_text(payload, encoding="utf-8")

    verifier = ProblemVerifyTestsTool()
    res_no_manifest = verifier._check_scale_distribution(str(t_single))
    assert "tiny" not in res_no_manifest["effective_scale_buckets"]
    assert "tiny" not in res_no_manifest["first_integer_buckets"]
    assert res_no_manifest["effective_scale_buckets"].get("large") == 1
    assert res_no_manifest["min_effective_scale"] == 200000

    # With manifest.multi_test=True and diverse cases, suite passes
    m_mt = default_manifest("MT")
    m_mt.multi_test = True
    m_mt.constraints = {"n": {"min": 1, "max": 200000}}
    save_manifest(str(p_single), m_mt)
    (t_single / "02.in").write_text("1\n1\n5\n", encoding="utf-8")
    (t_single / "03.in").write_text("1\n50\n" + " ".join(["3"] * 50) + "\n", encoding="utf-8")
    res_mt = verifier._check_scale_distribution(str(t_single))
    assert res_mt["passed"] is True
    assert res_mt["effective_scale_buckets"] == {"tiny": 1, "medium": 1, "large": 1}

    # 2. Uniform n=1 suite (>= 3 cases) collapses to 1 bucket and MUST fail
    p_uniform = tmp_path / "uniform_tiny"
    t_uniform = p_uniform / "tests"
    t_uniform.mkdir(parents=True)
    m_big = default_manifest("UniformFail")
    m_big.constraints = {"n": {"min": 1, "max": 100000}}
    save_manifest(str(p_uniform), m_big)
    for i in range(1, 6):
        (t_uniform / f"{i:02d}.in").write_text("1\n", encoding="utf-8")
    res_uniform = verifier._check_scale_distribution(str(t_uniform))
    assert res_uniform["passed"] is False
    assert res_uniform["non_empty_scale_bucket_count"] == 1
    assert res_uniform["narrow_constraint_exempt"] is False

    # 3. Narrow constraint (n_max <= 10) exempts single-bucket collapse
    p_narrow = tmp_path / "narrow_ok"
    t_narrow = p_narrow / "tests"
    t_narrow.mkdir(parents=True)
    m_narrow = default_manifest("Narrow")
    m_narrow.constraints = {"n": {"min": 1, "max": 10}}
    save_manifest(str(p_narrow), m_narrow)
    for i, val in enumerate((2, 4, 6, 8), 1):
        (t_narrow / f"{i:02d}.in").write_text(f"{val}\n", encoding="utf-8")
    res_narrow = verifier._check_scale_distribution(str(t_narrow))
    assert res_narrow["passed"] is True
    assert res_narrow["narrow_constraint_exempt"] is True

    # 4. Mode-prefixed communication problem uses second token X instead of binary mode flag
    p_mode = tmp_path / "mode_comm"
    t_mode = p_mode / "tests"
    t_mode.mkdir(parents=True)
    m_mode = default_manifest("ModeComm", problem_type="communication", oracle_mode="interactor_only")
    m_mode.constraints = {"X": {"min": 0, "max": 15}, "mode": {"min": 0, "max": 1}}
    save_manifest(str(p_mode), m_mode)
    for idx, payload_txt in enumerate(("0 3\n", "1 5\n", "1 12\n"), 1):
        (t_mode / f"{idx:02d}.in").write_text(payload_txt, encoding="utf-8")
    res_mode_ok = verifier._check_scale_distribution(str(t_mode))
    assert res_mode_ok["passed"] is True
    assert res_mode_ok["effective_scale_buckets"] == {"small": 2, "medium": 1}

    for idx, payload_txt in enumerate(("0 1\n", "1 1\n", "1 1\n"), 1):
        (t_mode / f"{idx:02d}.in").write_text(payload_txt, encoding="utf-8")
    res_mode_fail = verifier._check_scale_distribution(str(t_mode))
    assert res_mode_fail["passed"] is False
    assert res_mode_fail["effective_scale_buckets"] == {"tiny": 3}


def test_boundary_coverage_uses_effective_scale_for_multitest(tmp_path: Path) -> None:
    """_check_boundary_coverage must inspect case scale rather than T on multi-test suites."""
    pdir = tmp_path / "bc_mt"
    tdir = pdir / "tests"
    tdir.mkdir(parents=True)
    manifest = default_manifest("BCMT")
    manifest.multi_test = True
    manifest.constraints = {"n": {"min": 1, "max": 200000}}
    save_manifest(str(pdir), manifest)

    (tdir / "01.in").write_text("1\n1\n42\n", encoding="utf-8")
    (tdir / "02.in").write_text("1\n200000\n" + " ".join(["1"] * 50) + "\n", encoding="utf-8")

    res = ProblemVerifyTestsTool()._check_boundary_coverage(str(tdir), manifest)
    assert res["passed"] is True
    assert res["observed_min"] == 1
    assert res["observed_max"] == 200000

    # Without T=1, n=200000 case, boundary_coverage fails cleanly even if T=200
    (tdir / "02.in").write_text("200\n500\n1 2\n", encoding="utf-8")
    res_miss = ProblemVerifyTestsTool()._check_boundary_coverage(str(tdir), manifest)
    assert res_miss["passed"] is False
    assert res_miss["observed_max"] == 500


@pytest.mark.asyncio
async def test_statement_consistency_blocks_val_mismatch_and_renders_markdown_and_summary(
    tmp_path: Path,
) -> None:
    """val.cpp max=1000 vs statement 10^5 must set passed=False and render table + summary."""
    pdir = tmp_path / "stmt_block"
    for sub in ("files", "solutions", "statements", "tests"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)

    (pdir / "statements" / "README.md").write_text(
        "# Test Problem\n\n"
        "## 输入格式\n\n给定整数 $n$（$1 \\le n \\le 10^5$）。\n\n"
        "## 样例\n\n```text\n3\n```\n",
        encoding="utf-8",
    )
    (pdir / "statements" / "tutorial.md").write_text(
        "# Tutorial\n\n" + "Detailed O(n) algorithmic analysis and proof of correctness. " * 3,
        encoding="utf-8",
    )
    (pdir / "solutions" / "sol.cpp").write_text(
        "#include <iostream>\nint main(){int n; if(std::cin>>n) std::cout<<n<<'\\n';}\n",
        encoding="utf-8",
    )
    (pdir / "files" / "val.cpp").write_text(
        '#include "testlib.h"\n'
        "int main(int argc, char* argv[]) {\n"
        "  registerValidation(argc, argv);\n"
        '  inf.readInt(1, 1000, "n");\n'
        "  inf.readEof();\n"
        "}\n",
        encoding="utf-8",
    )
    for i, val in enumerate((1, 5, 100, 1000), 1):
        (pdir / "tests" / f"{i:02d}.in").write_text(f"{val}\n", encoding="utf-8")
        (pdir / "tests" / f"{i:02d}.ans").write_text(f"{val}\n", encoding="utf-8")

    manifest = default_manifest("StmtBlock")
    manifest.constraints = {"n": {"min": 1, "max": 100000}, "q_max": 50000}
    manifest.quality_gates.require_tests_verified = False
    manifest.quality_gates.require_limit_semantics = False
    manifest.quality_gates.require_validator_check = False
    manifest.quality_gates.require_wrong_solution_kill = False
    save_manifest(str(pdir), manifest)

    set_section(str(pdir), "test_manifest", {"tests": [{"in_file": "01.in", "type_param": "1"}]})

    sc = ProblemAuditTool()._statement_consistency(pdir, manifest, {"tests": [1]})
    assert sc["passed"] is False
    assert sc["needs_human_review"] is True
    assert sc["validator_bound_mismatches"]
    assert sc["validator_bound_mismatches"][0]["var"] == "n"
    assert sc["validator_bound_mismatches"][0]["max"] == 1000
    assert "n" in sc["message"]
    assert "1000" in sc["message"]
    assert "100000" in sc["message"]
    assert "q_max" in sc["message"]
    assert "n" in sc["review_reason"]
    assert "q_max" in sc["review_reason"]

    audit_res = await ProblemAuditTool().execute(problem_dir=str(pdir), mode="full")
    assert audit_res.success
    assert audit_res.data["decision"] == "no_go"
    assert any(
        b.get("gate") == "statement_consistency" and "1000" in str(b.get("reason", ""))
        for b in audit_res.data["blocking_issues"]
    )

    payload = audit_res.to_dict()
    md = format_audit_markdown(payload)
    assert "## Statement Consistency & Communication Metrics" in md
    assert "| Variable | Validator Range | Reason |" in md
    assert "| `n` | `[1, 1000]` |" in md
    assert "100000" in md
    assert "**Missing Constraint Terms from Statement:**" in md
    assert "q_max (expected bound 50000)" in md

    summary = format_audit_summary(payload)
    assert "STMT_CONSISTENCY: passed=False mismatches=1 vars=[n] missing_terms=1" in summary


def test_report_format_renders_consistency_on_passed_true_and_escapes_adversarial() -> None:
    """Section renders when passed=True with missing terms/mismatches and neutralizes injections."""
    payload_review: dict[str, Any] = {
        "success": True,
        "error": None,
        "data": {
            "decision": "go",
            "mode": "full",
            "standalone": False,
            "detected_layout": "autocode",
            "problem_dir": "/tmp/review",
            "blocking_issues": [],
            "risk_report": {
                "warnings": [],
                "statement_consistency": {
                    "passed": True,
                    "needs_human_review": True,
                    "message": "",
                    "review_reason": "missing statement constraint terms: m (expected bound 500000)",
                    "validator_bound_mismatches": [],
                    "constraint_terms_missing_from_statement": ["m (expected bound 500000)"],
                },
            },
        },
    }
    md_review = format_audit_markdown(payload_review)
    assert "## Statement Consistency & Communication Metrics" in md_review
    assert "**REVIEW**" in md_review
    assert "m (expected bound 500000)" in md_review
    sum_review = format_audit_summary(payload_review)
    assert "STMT_CONSISTENCY: passed=True mismatches=0 missing_terms=1" in sum_review

    # Adversarial escaping in validator_bound_mismatches & missing terms
    payload_adv: dict[str, Any] = {
        "success": True,
        "error": None,
        "data": {
            "decision": "no_go",
            "mode": "full",
            "standalone": True,
            "detected_layout": "auto",
            "problem_dir": "/tmp/adv",
            "blocking_issues": [],
            "risk_report": {
                "warnings": [],
                "statement_consistency": {
                    "passed": False,
                    "message": "bad | msg <script>\x1b[31mRED\x1b[0m",
                    "validator_bound_mismatches": [
                        {
                            "var": "n|evil\n# Heading",
                            "min": 1,
                            "max": 1000,
                            "reason": "max=1000 != 10^5 | <img src=x>",
                        }
                    ],
                    "constraint_terms_missing_from_statement": ["k\n# FakeSection <script>"],
                },
            },
        },
    }
    md_adv = format_audit_markdown(payload_adv)
    assert "\x1b" not in md_adv
    assert "<script>" not in md_adv
    assert "<img " not in md_adv
    assert "\n# Heading" not in md_adv
    assert "\n# FakeSection" not in md_adv
    assert r"n\|evil" in md_adv

    sum_adv = format_audit_summary(payload_adv)
    assert "\x1b" not in sum_adv
    assert "\n# Heading" not in sum_adv
    assert "STMT_CONSISTENCY: passed=False mismatches=1 vars=[n|evil # Heading] missing_terms=1" in sum_adv


def test_e1_log_decade_gap_2d_regime_and_strict_gate(tmp_path: Path) -> None:
    """Cover E1: log-decade vacuum warning (and strict blocking) + 2D joint-regime checks."""
    import asyncio

    from autocode_mcp.tools.audit import ProblemAuditTool
    from autocode_mcp.tools.test_verify import ProblemVerifyTestsTool
    from autocode_mcp.workflow.manifest import default_manifest, save_manifest
    from autocode_mcp.workflow.models import SolutionEntry

    prob = tmp_path / "e1_gap"
    (prob / "statements").mkdir(parents=True)
    (prob / "solutions").mkdir(parents=True)
    (prob / "files").mkdir(parents=True)
    (prob / "tests").mkdir(parents=True)

    manifest = default_manifest(prob.name, str(prob))
    manifest.constraints = {"n": {"min": 1, "max": 1000000000}, "s": {"min": 1, "max": "n"}}
    manifest.solutions = [
        SolutionEntry(name="sol", path="solutions/sol.cpp", role="main", expected="pass")
    ]
    manifest.oracle_mode = "interactor_only"
    save_manifest(str(prob), manifest)

    (prob / "statements" / "README.md").write_text(
        "# Gap\n\n时间限制：1000 ms\n内存限制：256 MiB\n\n给定 $1 \\le n \\le 10^9, 1 \\le s \\le n$。\n",
        encoding="utf-8",
    )
    (prob / "solutions" / "sol.cpp").write_text(
        "// Time Complexity: O(1)\n#include <iostream>\nint main(){ long long n,s; if(std::cin>>n>>s) std::cout<<n<<'\\n'; return 0;}\n",
        encoding="utf-8",
    )
    (prob / "files" / "val.cpp").write_text(
        "#include <iostream>\n"
        "int main(){ long long n,s; if(!(std::cin>>n>>s)) return 1; return (1<=n && n<=1000000000LL && 1<=s && s<=n)?0:1; }\n",
        encoding="utf-8",
    )
    (prob / "files" / "gen.cpp").write_text("int main(){return 0;}\n", encoding="utf-8")

    # 10+ cases spanning {1..600} and {1e9}, leaving [10^3, 10^8] decades empty + missing extreme boundary s
    scales = [
        (1, 1),
        (2, 1),
        (5, 3),
        (10, 5),
        (50, 25),
        (200, 100),
        (600, 300),
        (1000000000, 500000000),
        (1000000000, 400000000),
        (1000000000, 600000000),
    ]
    for idx, (n_val, s_val) in enumerate(scales, start=1):
        (prob / "tests" / f"{idx:02d}.in").write_text(f"{n_val} {s_val}\n", encoding="utf-8")
        (prob / "tests" / f"{idx:02d}.ans").write_text(f"{n_val}\n", encoding="utf-8")

    sd = ProblemVerifyTestsTool()._check_scale_distribution(
        str(prob / "tests"), manifest=manifest
    )
    assert sd["passed"] is True  # backward-compatible warning mode by default
    assert sd["scale_continuity_passed"] is False
    kinds = {w["kind"] for w in sd["scale_gap_warnings"]}
    assert "log_decade_gap" in kinds
    assert "extreme_boundary_position_missing" in kinds

    manifest.audit_gates.require_scale_continuity = True
    sd_strict = ProblemVerifyTestsTool()._check_scale_distribution(
        str(prob / "tests"), manifest=manifest
    )
    assert sd_strict["passed"] is False

    # Reset require_scale_continuity and verify problem_audit strict=True turns warning into blocking
    manifest.audit_gates.require_scale_continuity = False
    save_manifest(str(prob), manifest)
    audit_default = asyncio.run(
        ProblemAuditTool().execute(problem_dir=str(prob), mode="quick", strict=False)
    )
    assert any(
        w.get("gate") == "scale_gap_warning"
        for w in audit_default.data["risk_report"]["warnings"]
    )
    audit_strict = asyncio.run(
        ProblemAuditTool().execute(problem_dir=str(prob), mode="quick", strict=True)
    )
    assert audit_strict.data["decision"] == "no_go"
    assert any(
        b.get("gate") == "scale_distribution"
        for b in audit_strict.data["blocking_issues"]
    )

    # Multi-test 2D joint regime check: (n <= 10^9, T <= 10^5) must NOT misclassify T as position [1, n]
    from autocode_mcp.tools.verify_static_checks import _check_log_decade_and_joint_regimes

    mt_manifest = default_manifest("e1_mt", str(prob))
    mt_manifest.multi_test = True
    mt_rows = [
        [2, 5],
        [50, 10000],
        [500, 1000],
        [5000, 10],
        [20000, 5],
        [500000, 10],
        [5000000, 10],
        [50000000, 10],
        [500000000, 10],
        [1000000000, 10],
    ]
    mt_bounds = [
        {"var": "group_t", "min": 1, "max": 10, "source": "read_scalar"},
        {"var": "n", "min": 1, "max": 1000000000, "source": "read_scalar"},
        {"var": "k", "min": 1, "max": 100000, "source": "read_scalar"},
    ]
    _, mt_gaps = _check_log_decade_and_joint_regimes(
        parsed_effective_scales=[r[0] for r in mt_rows],
        header_rows=mt_rows,
        expected_max=1000000000,
        total_files=len(mt_rows),
        validator_bounds=mt_bounds,
        manifest=mt_manifest,
    )
    assert all(g["kind"] != "extreme_boundary_position_missing" for g in mt_gaps), mt_gaps
    assert any(g["kind"] == "joint_regime_gap" and g["var"] == "k" for g in mt_gaps), mt_gaps


def test_e3_symbolic_validator_bounds_smt_and_coupled_witnesses(tmp_path: Path) -> None:
    """Cover E3: extract symbolic max_expr (s <= n, m <= n*(n-1)) and synthesize coupled boundary witnesses."""
    from autocode_mcp.tools.audit_constraints import _extract_validator_bounds
    from autocode_mcp.utils.smt_constraints import audit_manifest_constraints
    from autocode_mcp.workflow.manifest import default_manifest

    val_cpp = tmp_path / "val.cpp"
    val_cpp.write_text(
        """
#include "testlib.h"
int main(int argc, char* argv[]) {
    registerValidation(argc, argv);
    int T = inf.readInt(1, 1000, "T");
    inf.readEoln();
    int n = inf.readInt(1, 100000, "n");
    inf.readSpace();
    int s = inf.readInt(1, n, "s");
    inf.readSpace();
    long long m = inf.readLong(0LL, 1LL * n * (n - 1), "m");
    inf.readEoln();
    inf.readEof();
    return 0;
}
""",
        encoding="utf-8",
    )
    bounds = _extract_validator_bounds(val_cpp)
    by_var = {b["var"]: b for b in bounds}
    assert by_var["s"]["min"] == 1
    assert by_var["s"]["max_expr"] == "n"
    assert by_var["m"]["min"] == 0
    assert by_var["m"]["max_expr"] is not None and "n" in by_var["m"]["max_expr"]

    manifest = default_manifest("e3_smt", str(tmp_path))
    manifest.constraints = {"n": {"min": 1, "max": 100000}, "s": {"min": 1, "max": 100000}}
    res = audit_manifest_constraints(manifest, validator_bounds=bounds)
    assert res.global_satisfiable is True
    witness_names = res.boundary_witnesses
    assert any(
        name.startswith("coupled_n_max_s_max") and assign["s"] == assign["n"] == 100000
        for name, assign in witness_names.items()
    ), witness_names
    assert any(
        name.startswith("coupled_n_max_s_min") and assign["n"] == 100000 and assign["s"] == 1
        for name, assign in witness_names.items()
    ), witness_names


def test_v411_int64_uint64_scale_digits_column_alignment_and_seed_skip() -> None:
    """Cover v4.1.1: 10^18/INT64_MAX/UINT64_MAX scale parsing, None column preservation, and seed skip."""
    from autocode_mcp.tools.verify_static_checks import (
        _check_log_decade_and_joint_regimes,
        _extract_effective_scale,
        _extract_header_int_row,
        _parse_int_token,
    )

    assert _parse_int_token("1000000000000000000") == 10**18
    assert _parse_int_token("9223372036854775807") == (1 << 63) - 1
    assert _parse_int_token("18446744073709551615") == (1 << 64) - 1
    assert _parse_int_token("100000000000000000000") is None  # 21 digits rejected safely

    sample_1e18 = "1000000000000000000 48 853358974749688003\n"
    assert _extract_effective_scale(sample_1e18) == 10**18
    assert _extract_header_int_row(sample_1e18) == [10**18, 48, 853358974749688003]

    # Non-integer or over-budget col_0 must keep None in col 0 instead of left-shifting col 1 -> col 0
    assert _extract_header_int_row("ENCODE 48 853358974749688003\n") == [
        None,
        48,
        853358974749688003,
    ]
    assert _extract_header_int_row("100000000000000000000 48 853358974749688003\n") == [
        None,
        48,
        853358974749688003,
    ]

    # 10+ rows mimicking (n <= 10^18, k <= 50, seed <= 10^18) must produce 0 joint-regime warnings
    rows = [
        [1, 0, 453777164752109947],
        [50, 12, 123456],
        [500, 20, 999999],
        [5000, 30, 123],
        [50000, 45, 456],
        [10**7, 50, 789],
        [10**10, 40, 10000],
        [10**12, 48, 20000],
        [10**14, 49, 30000],
        [10**16, 50, 40000],
        [10**18, 48, 853358974749688003],
    ]
    bounds = [
        {"var": "n", "min": 1, "max": 10**18, "source": "read_scalar"},
        {"var": "k", "min": 0, "max": 50, "source": "read_scalar"},
        {"var": "seed", "min": 0, "max": 10**18, "source": "read_scalar"},
    ]
    decades, gaps = _check_log_decade_and_joint_regimes(
        parsed_effective_scales=[int(r[0]) for r in rows if r[0] is not None],
        header_rows=rows,
        expected_max=10**18,
        total_files=len(rows),
        validator_bounds=bounds,
    )
    assert "18" in decades and decades["18"] == 1
    assert not any(g.get("var") in {"k", "seed"} for g in gaps), gaps


def test_v420_statement_samples_unbounded_vars_limits_and_multi_var_boundaries(tmp_path: Path) -> None:
    """Cover v4.2.0 #1, #5, #7: sample blocks/unbounded vars/limits, boundary mins & pq denoise, semantic names."""
    from autocode_mcp.tools.audit import ProblemAuditTool
    from autocode_mcp.tools.test_verify import ProblemVerifyTestsTool
    from autocode_mcp.tools.verify_static_checks import _check_log_decade_and_joint_regimes
    from autocode_mcp.workflow.manifest import default_manifest

    # #1a: Missing sample code blocks + unbounded variable k + missing time/memory limits
    pkg = tmp_path / "cn_missing_samples"
    for d in ("statement", "solution", "data/sample", "data/test"):
        (pkg / d).mkdir(parents=True, exist_ok=True)
    (pkg / "statement" / "zh-cn.md").write_text(
        "# 缺样例与无界参数\n\n"
        "### Input\n一行四个正整数 $n,k,p,q$，其中 $3\\le n\\le 2\\cdot 10^5$，$1\\le p,q\\le 2\\times 10^3$。\n\n"
        "### Output\n输出一个整数。\n\n"
        "## 提示\n- 第一个样例输出 0，第三个样例中 $n < k$。\n",
        encoding="utf-8",
    )
    (pkg / "tutorial.md").write_text("# Editorial\n\n" + "Linear recurrence simulation. " * 6, encoding="utf-8")
    (pkg / "solution" / "std.cpp").write_text(
        "#include <iostream>\nint main(){int n,k,p,q; std::cin>>n>>k>>p>>q; std::cout<<0<<'\\n';}\n",
        encoding="utf-8",
    )
    (pkg / "data" / "sample" / "sample1.in").write_text("3 1 1 1\n", encoding="utf-8")
    (pkg / "data" / "sample" / "sample1.out").write_text("0\n", encoding="utf-8")
    for idx, n_val in enumerate((100, 1000, 200000), start=1):
        (pkg / "data" / "test" / f"case_{idx:02d}.in").write_text(f"{n_val} 5 10 20\n", encoding="utf-8")
        (pkg / "data" / "test" / f"case_{idx:02d}.out").write_text("0\n", encoding="utf-8")

    tool = ProblemAuditTool()
    m = tool._infer_standalone_manifest(pkg, layout="standard_cn")
    sc = tool._statement_consistency(pkg, m, {})
    assert sc["passed"] is False
    assert sc["has_samples"] is False
    assert sc["unbounded_input_vars"] == ["k"]
    assert sc["missing_statement_limits"] == ["time_limit", "memory_limit"]
    assert sc["limits_source"] == "default_fallback"

    # #1b: Union across subtasks + 3-chain inequality (`1 <= k <= n <= 5000`) + `## 样例 -> ### 输入 -> ## 输出`
    stmt_union = (
        "# 联合约束\n\n时间限制：1000 ms；内存限制：256 MiB。\n\n"
        "## 输入格式\n第一行两个整数 $n, q$。\n\n"
        "## 输出格式\n输出答案。\n\n"
        "对于 $30\\%$ 的数据，$n, q \\le 10^3$。\n"
        "对于 $100\\%$ 的数据，$1 \\le k \\le n \\le 5000$，$1 \\le q \\le 2 \\times 10^5$。\n\n"
        "## 样例\n### 输入\n```text\n1 2\n```\n## 输出\n```text\n0\n```\n"
    )
    pkg2 = tmp_path / "union_stmt"
    (pkg2 / "statement").mkdir(parents=True)
    (pkg2 / "statement" / "zh-cn.md").write_text(stmt_union, encoding="utf-8")
    (pkg2 / "tutorial.md").write_text("# Editorial\n\n" + "Detailed optimal analysis. " * 6, encoding="utf-8")
    m2 = tool._infer_standalone_manifest(pkg2, layout="standard_cn")
    sc2 = tool._statement_consistency(pkg2, m2, {})
    assert sc2["passed"] is True, sc2
    assert sc2["sample_block_count"] == 2
    assert sc2["statement_var_bounds"]["n"] == {"min": 1, "max": 5000}
    assert sc2["statement_var_bounds"]["k"] == {"min": 1, "max": 5000}
    assert sc2["statement_var_bounds"]["q"] == {"min": 1, "max": 200000}
    assert sc2["missing_statement_limits"] == []

    # #5: Direct multi-variable min/max boundary coverage + small constant param p,q de-noising
    verifier = ProblemVerifyTestsTool()
    bc = verifier._check_boundary_coverage(
        str(pkg / "data" / "test"),
        default_manifest("bc"),
        statement_var_bounds=sc["statement_var_bounds"],
        declared_input_vars=sc["first_line_input_vars"],
    )
    assert bc["passed"] is False
    assert any("variable n stated min=3, actual min in tests=100" in msg for msg in bc["missing_messages"])
    assert any("variable p stated min=1, actual min in tests=10" in msg for msg in bc["missing_messages"])

    rows_pq = [[3 + i * 20000, 1, 2000, 2000] for i in range(10)]
    vb_pq = [
        {"var": "n", "min": 3, "max": 200000, "source": "read_scalar"},
        {"var": "k", "min": 1, "max": 10, "source": "read_scalar"},
        {"var": "p", "min": 1, "max": 2000, "source": "read_scalar"},
        {"var": "q", "min": 1, "max": 2000, "source": "read_scalar"},
    ]
    _, pq_gaps = _check_log_decade_and_joint_regimes(
        parsed_effective_scales=[int(r[0]) for r in rows_pq if r[0] is not None],
        header_rows=rows_pq,
        expected_max=200000,
        total_files=len(rows_pq),
        validator_bounds=vb_pq,
    )
    assert not any(g.get("var") in {"p", "q"} for g in pq_gaps), pq_gaps

    # #7: Paired semantic & leading-digit filenames pass in standalone (`allow_prefixed_names=True`)
    sem_dir = tmp_path / "semantic_tests"
    sem_dir.mkdir()
    for name in ("deep_chain", "alternating", "01_carpet_full"):
        (sem_dir / f"{name}.in").write_text("1\n", encoding="utf-8")
        (sem_dir / f"{name}.out").write_text("1\n", encoding="utf-8")
    fc_standalone = verifier._check_file_count(str(sem_dir), ".out", allow_prefixed_names=True)
    assert fc_standalone["passed"] is True
    fc_managed = verifier._check_file_count(str(sem_dir), ".out", allow_prefixed_names=False)
    assert fc_managed["passed"] is False

    # Missing answer pair still fails even in standalone mode
    (sem_dir / "unpaired.in").write_text("2\n", encoding="utf-8")
    fc_unpaired = verifier._check_file_count(str(sem_dir), ".out", allow_prefixed_names=True)
    assert fc_unpaired["passed"] is False
    assert fc_unpaired["missing_ans"] == ["unpaired.in"]

    # Review regressions: comma-separated symbolic bounds `1 <= u, v <= n`, `[0, 2^{32})` + T/t non-collision,
    # descending >= chains + strict `<`, bold `**Sample Input**` headers, and leading-digit duplicate stems `01_a.in`/`01_b.in`.
    from autocode_mcp.tools.audit_constraints import (
        _audit_protocol_boundary_consistency,
        _extract_statement_var_bounds,
    )

    sym_stmt = (
        "# Sym Graph\n\n时间限制：1000 ms；内存限制：256 MiB。\n\n"
        "## Input\n第一行整数 $n, m$。接下来每行两个整数 $u, v$。\n"
        "$10^5 \\ge n > 0$，$0 \\le m \\le 2 \\times 10^5$，$1 \\le u, v \\le n$。\n\n"
        "## Output\n输出一个整数。\n\n"
        "**Sample Input 1**\n```text\n2 1\n1 2\n```\n**Sample Output 1**\n```text\n1\n```\n"
    )
    sym_pkg = tmp_path / "sym_graph"
    (sym_pkg / "statement").mkdir(parents=True)
    (sym_pkg / "statement" / "zh-cn.md").write_text(sym_stmt, encoding="utf-8")
    (sym_pkg / "tutorial.md").write_text("# Editorial\n\n" + "Graph BFS proof and analysis. " * 6, encoding="utf-8")
    m_sym = tool._infer_standalone_manifest(sym_pkg, layout="standard_cn")
    sc_sym = tool._statement_consistency(sym_pkg, m_sym, {})
    assert sc_sym["unbounded_input_vars"] == []
    assert sc_sym["sample_block_count"] == 2
    assert sc_sym["passed"] is True
    assert _extract_statement_var_bounds("0 < k <= n <= 100") == {
        "k": {"min": 1, "max": 100},
        "n": {"min": 1, "max": 100},
    }
    assert sc_sym["statement_var_bounds"]["n"] == {"min": 1, "max": 100000}

    proto_stmt = (
        "# Proto\n## Input\n第一行整数 $T$（$1 \\le T \\le 10^5$）。\n"
        "询问 `? x`，取值范围 `[0, 2^{32})`。\n## Output\n输出答案。\n"
    )
    judge_c = tmp_path / "judge_c.cpp"
    judge_c.write_text(
        "int main(){\n"
        "  int t = ouf.readInt(1, 3, \"t\");\n"
        "  if (x < 0 || x > 4294967295LL) return 1;\n"
        "}\n",
        encoding="utf-8",
    )
    pb_ok = _audit_protocol_boundary_consistency(proto_stmt, judge_c)
    assert pb_ok["passed"] is True, pb_ok

    lead_dir = tmp_path / "lead_dups"
    lead_dir.mkdir()
    for stem in ("01_a", "01_b"):
        (lead_dir / f"{stem}.in").write_text("1\n", encoding="utf-8")
        (lead_dir / f"{stem}.out").write_text("1\n", encoding="utf-8")
    assert verifier._check_file_count(str(lead_dir), ".out", allow_prefixed_names=True)["passed"] is True
