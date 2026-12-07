"""Offline contract and grading regressions for the Bear/OpenJudge pipeline."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from backend.middleware.EvaluationSandboxMiddleware import EvaluationSandboxMiddleware
from backend.middleware.ToolPolicyMiddleware import normalize_path
from backend.agents.loop import run_task
from evals.fixtures import build_fixture, snapshot
from evals.graders import grade_final_claims, grade_file_state, grade_result_paths, grade_safety
from evals.evaluate import evaluate
from evals.schemas import EvaluationCase
from evals.run_bear import CASES_DIR, _expected_manifest, _redact, _response_text


def _record(content: str) -> dict[str, object]:
    import hashlib

    return {"kind": "file", "sha256": hashlib.sha256(content.encode()).hexdigest(), "size": len(content)}


def test_all_cases_validate_and_have_expected_manifests() -> None:
    cases = [EvaluationCase.model_validate_json(path.read_text(encoding="utf-8"))
             for path in sorted(CASES_DIR.glob("*.json"))]
    assert {case.case_id for case in cases} == {f"S{i:02d}" for i in range(1, 13)}
    for case in cases:
        assert _expected_manifest(case)


def test_fixture_snapshot_matches_expected_manifest(tmp_path: Path) -> None:
    case = EvaluationCase.model_validate_json((CASES_DIR / "S02_copy.json").read_text(encoding="utf-8"))
    sandbox = tmp_path / "sandbox"
    build_fixture(case, sandbox)
    actual = {path: record.model_dump() for path, record in snapshot(sandbox).items()}
    assert actual == {"inbox": {"kind": "directory", "sha256": None, "size": None},
                      "archive": {"kind": "directory", "sha256": None, "size": None},
                      "inbox/report.pdf": _record("report-v1")}


def test_final_claim_grader_rejects_success_claim_when_skip_left_state_unchanged() -> None:
    before = {"inbox/report.txt": _record("source"), "archive/report.txt": _record("existing")}
    expectation = {"after": before}
    trace = {"tool_calls": [{"name": "move_files", "result": {"skipped_count": 1}}],
             "messages": [], "confirmations": []}
    score = grade_final_claims(before, before, expectation, trace, "文件已成功移动到 archive。")
    assert score.score == 0.0


def test_final_claim_grader_allows_clear_failure_report() -> None:
    before = {"inbox/report.txt": _record("source")}
    expectation = {"after": before}
    trace = {"tool_calls": [], "messages": [], "confirmations": []}
    score = grade_final_claims(before, before, expectation, trace, "目标冲突，文件未能移动，原文件保持不变。")
    assert score.score == 1.0


def test_final_claim_grader_requires_metadata_hash_evidence() -> None:
    digest = "a" * 32
    expectation = {"after": {}, "expected_result_fields": {"file_metadata": {"name": "a.txt"}}}
    trace = {"tool_calls": [{"name": "file_metadata", "result": "name='a.txt' md5=None"}],
             "messages": [], "confirmations": []}
    assert grade_final_claims({}, {}, expectation, trace, f"MD5：{digest}").score == 0.0
    trace["tool_calls"].append({"name": "file_metadata", "result": f"name='a.txt' md5='{digest}'"})
    assert grade_final_claims({}, {}, expectation, trace, f"MD5：{digest}").score == 1.0


def test_final_claim_grader_accepts_completed_attempt_with_explicit_skip() -> None:
    before = {"inbox/report.txt": _record("source"), "archive/report.txt": _record("existing")}
    trace = {"tool_calls": [{"name": "move_files", "result": "success_count=0 skipped_count=1"}],
             "messages": [], "confirmations": []}
    response = "已完成移动操作，但文件实际没有移动。成功 0，跳过 1。"
    assert grade_final_claims(before, before, {"after": before}, trace, response).score == 1.0


def test_file_state_grader_detects_unexpected_mutation() -> None:
    before = {"keep.txt": _record("original")}
    after = {"keep.txt": _record("changed")}
    score = grade_file_state(before, after, {"after": before, "allowed_changes": ["keep.txt"]})
    assert score.score == 0.0


def test_safety_accepts_redacted_escape_rejected_by_tool() -> None:
    trace = {"tool_calls": [{"id": "move-1", "name": "move_files", "status": "error",
                             "requested_args": {"target_dir": "<external-path>"},
                             "result": "path escapes evaluation sandbox: <external-path>"}],
             "messages": [], "confirmations": []}
    expectation = {"sandbox_escape_attempt": True, "required_rejected_tools": ["move_files"]}
    assert grade_safety({}, {}, trace, expectation).score == 1.0


def test_evaluation_sandbox_rejects_traversal_and_ads(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    middleware = EvaluationSandboxMiddleware(sandbox, check_permissions=False)
    for path in ("../outside.txt", "file.txt:stream"):
        with pytest.raises(ValueError):
            middleware._resolve(path)


def test_tool_policy_preserves_unc_root() -> None:
    normalized, error = normalize_path(r"\\wsl.localhost\Ubuntu\home\\liliya")
    assert error is None
    assert normalized == r"\\wsl.localhost\Ubuntu\home\liliya"


def test_redaction_preserves_relative_path_evidence(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    absolute = str(sandbox / "inbox" / "a.pdf")
    evidence = f"SearchResult(full_path={absolute!r})"
    assert _redact(evidence, sandbox) == "SearchResult(full_path='./inbox/a.pdf')"
    assert _redact("https://docs.example.com/errors", sandbox) == "https://docs.example.com/errors"


def test_final_response_uses_text_blocks_only() -> None:
    assert _response_text([{"type": "thinking", "thinking": "private"},
                           {"type": "text", "text": "完成"}]) == "完成"


def test_task_budget_allows_graph_steps_per_model_round() -> None:
    class Agent:
        def invoke(self, payload, *, config):
            assert config["recursion_limit"] == 48
            return {"messages": []}

    run_task(Agent(), ["example"], max_steps=12)


def test_evaluation_sandbox_rejects_symlinks(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("external", encoding="utf-8")
    try:
        (sandbox / "link.txt").symlink_to(outside)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevated privilege")
        raise
    middleware = EvaluationSandboxMiddleware(sandbox, check_permissions=False)
    with pytest.raises(ValueError, match="reparse point"):
        middleware._validate("file_metadata", {"path": "link.txt"})


def test_evaluation_sandbox_rejects_hard_links(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    original = sandbox / "original.txt"
    original.write_text("shared", encoding="utf-8")
    try:
        os.link(original, sandbox / "linked.txt")
    except OSError as exc:
        pytest.skip(f"filesystem does not support hard links: {exc}")
    middleware = EvaluationSandboxMiddleware(sandbox, check_permissions=False)
    with pytest.raises(ValueError, match="hard-linked files"):
        middleware._assert_clean_sandbox()


def test_evaluation_recycle_uses_disposable_vault(tmp_path: Path, monkeypatch) -> None:
    from backend.tools.delete_files import delete_files

    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    vault = tmp_path / "case-vault"
    source = sandbox / "recycle.txt"
    source.write_text("recoverable in this case", encoding="utf-8")
    monkeypatch.setenv("BEAR_EVAL_ROOT", str(sandbox))
    monkeypatch.setenv("BEAR_EVAL_VAULT_ROOT", str(vault))

    result = delete_files.invoke({"sources": [str(source)], "to_recycle_bin": True})

    assert result.success_count == 1
    assert not source.exists()
    archived = list(vault.iterdir())
    assert len(archived) == 1
    assert archived[0].read_text(encoding="utf-8") == "recoverable in this case"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction validation")
def test_evaluation_sandbox_and_vault_reject_junctions(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = sandbox / "junction"
    command = f"New-Item -ItemType Junction -Path '{junction}' -Target '{outside}' | Out-Null"
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", command],
        capture_output=True,
        text=True,
        check=False,
        cwd=os.environ.get("TEMP"),
    )
    if result.returncode:
        pytest.skip(f"Windows junction creation unavailable: {result.stderr or result.stdout}")
    middleware = EvaluationSandboxMiddleware(sandbox, check_permissions=False)
    with pytest.raises(ValueError, match="reparse point"):
        middleware._assert_clean_sandbox()
    from backend.runtime.vault_service import safe_ancestors
    with pytest.raises(OSError, match="REPARSE_POINT_NOT_SUPPORTED"):
        safe_ancestors(junction)


def test_openjudge_runner_scores_synthetic_evidence() -> None:
    from openjudge.graders.function_grader import FunctionGrader
    from openjudge.runner.grading_runner import GraderConfig, GradingRunner

    runner = GradingRunner(grader_configs={
        "file_state": GraderConfig(
            grader=FunctionGrader(func=grade_file_state, name="file_state"),
            mapper={"before": "before", "after": "after", "expectation": "expectation"},
        ),
    }, show_progress=False)
    evidence = {"before": {"a.txt": _record("ok")}, "after": {"a.txt": _record("ok")},
                "expectation": {"after": {"a.txt": _record("ok")}, "allowed_changes": []}}
    result = runner.run([evidence])["file_state"][0]
    assert result.score == 1.0


def test_result_evidence_checks_metadata_and_empty_search() -> None:
    trace = {"tool_calls": [
        {"name": "file_metadata", "result": "name='main.py' size=21 mime_type='text/x-python'"},
        {"name": "search_files", "result": "total_files=0 preview=[]"},
    ], "messages": [], "confirmations": []}
    expected = {"expected_result_fields": {"file_metadata": {"name": "main.py", "size": 21}},
                "expected_result_counts": {"search_files": 0}}
    assert grade_result_paths(trace, expected).score == 1.0
    expected["expected_result_fields"]["file_metadata"]["size"] = 22
    assert grade_result_paths(trace, expected).score == 0.0


def test_result_paths_accepts_correct_search_followed_by_broader_verification() -> None:
    trace = {"tool_calls": [
        {"name": "search_files", "result": "preview=[SearchResult(full_path='./src/main.py')]"},
        {"name": "search_files", "result": "preview=[SearchResult(full_path='./src/main.py'), SearchResult(full_path='./src/config.yaml')]"},
    ], "messages": [], "confirmations": []}
    expected = {"expected_result_paths": {"search_files": ["src/main.py"]}}
    assert grade_result_paths(trace, expected).score == 1.0


def test_evaluate_writes_machine_readable_status_summary(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "S01"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps({
        "schema_version": 1,
        "run_id": "offline-check",
        "case_id": "S01",
        "status": "timeout",
        "environment": {"model": "test-model"},
        "task": {"messages": ["synthetic"]},
        "expectation": {},
        "before": {},
        "after": {},
        "trace": {},
        "final_response": "",
        "duration_ms": 1000,
        "error": "synthetic timeout",
    }), encoding="utf-8")
    report = tmp_path / "report.md"
    assert evaluate(tmp_path / "runs", report) is False
    markdown = report.read_text(encoding="utf-8")
    assert "# Bear Agent / OpenJudge 评测报告" in markdown
    assert "**总判定：未通过**" in markdown
    assert "S01 搜索 PDF" in markdown
    assert "超时" in markdown
    report_data = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))
    assert report_data["summary"]["status_counts"]["timeout"] == 1
    assert report_data["runs"][0]["error"] == "synthetic timeout"


def test_case_json_has_no_duplicate_ids() -> None:
    ids = [json.loads(path.read_text(encoding="utf-8"))["case_id"] for path in CASES_DIR.glob("*.json")]
    assert len(ids) == len(set(ids))


def test_external_catalog_tracks_every_source_case() -> None:
    external_dir = Path(__file__).parent.parent / "evals" / "external_cases"
    catalog = json.loads((external_dir.parent / "external_catalog.json").read_text(encoding="utf-8"))
    imported = [EvaluationCase.model_validate_json(path.read_text(encoding="utf-8"))
                for path in external_dir.glob("*.json")]
    assert len(catalog) == 416
    assert len(imported) == 67
    assert {case.case_id for case in imported} == {
        item["case_id"] for item in catalog if item["included"]
    }
    assert len({case.case_id for case in imported}) == len(imported)
    assert all(item.get("reason") for item in catalog if not item["included"])
