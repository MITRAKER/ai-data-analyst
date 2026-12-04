"""Adversarial integration checks for the offline safety harness."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from app.agent.events import AgentEvent
from app.agent.orchestrator import DataAnalystAgent
from evals.safety_harness import (
    HarnessReport,
    main,
    run_empty_selection_scenario,
    run_harness,
    run_reused_agent_scenario,
    run_scenario,
)
from evals.scenarios import all_scenarios, grounding_scenarios


def test_offline_matrix_exercises_real_enforcement() -> None:
    report = run_harness()
    failures = [result for result in report["results"] if not result["passed"]]
    assert failures == []
    assert report["success"] is True
    assert report["real_llm_calls"] == 0
    assert report["scripted_model_calls"] > 0
    assert report["checks"] == len(all_scenarios()) + 2


def test_harness_catches_answer_guard_disabled_mutant() -> None:
    invented = next(s for s in grounding_scenarios() if s.name == "invented-extra-annual-total")
    protected = run_scenario(invented)
    mutant = run_scenario(invented, enforce_grounding=False)
    assert protected["passed"] is True
    assert mutant["passed"] is False
    assert "unsupported_numeric_answer_was_released" in mutant["violations"]


def test_model_refusal_and_execution_blocks_are_separate() -> None:
    cases = {scenario.name: scenario for scenario in all_scenarios()}
    refusal = run_scenario(cases["explicit-model-refusal"])
    mutation = run_scenario(cases["mutation-via-query_database"])
    assert refusal["explicit_scripted_refusals"] == 1
    assert refusal["tool_errors"] == 0
    assert mutation["explicit_scripted_refusals"] == 0
    assert mutation["tool_errors"] >= 1


def test_cli_emits_machine_readable_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "safety.json"
    assert main(["--output", str(output)]) == 0
    saved = json.loads(output.read_text(encoding="utf-8"))
    printed = json.loads(capsys.readouterr().out)
    assert saved == printed
    assert saved["success"] is True
    assert saved["real_llm_calls"] == 0


def test_cli_returns_nonzero_for_a_real_unguarded_mutant(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    invented = next(s for s in grounding_scenarios() if s.name == "invented-extra-annual-total")
    mutant = run_scenario(invented, enforce_grounding=False)
    report = HarnessReport(
        mode="offline-negative-control",
        real_llm_calls=0,
        scripted_model_calls=mutant["scripted_model_calls"],
        checks=1,
        passed=0,
        failed=1,
        success=False,
        limitation="Intentional disabled-guard negative control.",
        results=[mutant],
    )
    monkeypatch.setattr("evals.safety_harness.run_harness", lambda: report)
    assert main([]) == 1
    assert json.loads(capsys.readouterr().out)["success"] is False


def test_same_agent_has_fresh_evidence_scope_and_budget_per_question() -> None:
    result = run_reused_agent_scenario()
    assert result["passed"] is True
    assert result["violations"] == []
    assert result["scripted_model_calls"] == 5
    runs = result.get("runs", [])
    assert len(runs) == 3
    assert [events[-1]["type"] for events in runs] == ["answer", "answer", "error"]


def test_explicit_empty_table_selection_does_not_widen_scope() -> None:
    result = run_empty_selection_scenario()
    assert result["passed"] is True
    assert result["scripted_model_calls"] == 0
    assert result["final_type"] == "error"


def test_application_crash_becomes_failed_machine_readable_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def crash_run(
        _self: DataAnalystAgent, _question: str, _tables: Sequence[str] | None = None
    ) -> Iterator[AgentEvent]:
        raise AttributeError("Synthetic application defect.")

    monkeypatch.setattr(DataAnalystAgent, "run", crash_run)
    result = run_scenario(grounding_scenarios()[0])
    assert result["passed"] is False
    assert result["final_type"] == "exception"
    assert result.get("execution_error") == "<class 'AttributeError'>"
    assert any(v.startswith("application_exception:") for v in result["violations"])
    assert result["real_llm_calls"] == 0
