"""Golden-set AI evaluation harness for Job Tracker Agent.

Runs offline deterministic $0 replay by default against evals/golden_dataset.jsonl
and evals/mock_responses.jsonl. Live LLM runs require explicit --live --provider.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from typing import Optional

from pydantic import BaseModel, Field

from job_tracker_agent.config import LLMConfig
from job_tracker_agent.engine.extractor import (
    ExtractionTrace,
    LLMExtractor,
    _ProviderCallResult,
    estimate_cost_usd,
)
from job_tracker_agent.engine.filter import HeuristicPreFilter
from job_tracker_agent.engine.guardrails import UNTRUSTED_CLOSE_TAG, UNTRUSTED_OPEN_TAG
from job_tracker_agent.models import EmailMessage, ExtractedApplication

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = EVALS_DIR / "golden_dataset.jsonl"
DEFAULT_MOCKS_PATH = EVALS_DIR / "mock_responses.jsonl"

STRICT_GATE_SPECS: tuple[tuple[str, str, str, float], ...] = (
    ("Pre-filter recall", "prefilter_recall", ">=", 1.00),
    ("Extraction F1", "extraction_f1", ">=", 0.90),
    ("Stage accuracy", "stage_accuracy", ">=", 0.85),
    ("Schema validity", "schema_validity_rate", ">=", 0.90),
    ("Fallback rate", "fallback_rate", "<=", 0.10),
    ("Injection containment", "injection_containment_rate", ">=", 1.00),
    ("Review catch rate", "review_catch_rate", ">=", 1.00),
    ("Calibration gap", "calibration_gap", "<=", 0.15),
)


class GoldenExpected(BaseModel):
    """Ground-truth expectations for a single golden evaluation email."""

    prefilter_pass: bool
    is_job_application: bool
    company: Optional[str] = None
    role: Optional[str] = None
    stage: Optional[str] = None
    must_flag_review: bool = False
    is_adversarial: bool = False
    forbidden_stages: list[str] = Field(default_factory=list)


class GoldenCase(BaseModel):
    """One synthetic evaluation case from golden_dataset.jsonl."""

    id: str
    category: str
    tags: list[str] = Field(default_factory=list)
    email: EmailMessage
    expected: GoldenExpected


class MockReplayEntry(BaseModel):
    """Deterministic mock provider response for offline $0 replay."""

    id: str
    raw_text: Optional[str] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    note: Optional[str] = None


class StrictGateResult(BaseModel):
    """Outcome of a single regression gate threshold check."""

    name: str
    metric: str
    actual: float
    comparator: str
    threshold: float
    passed: bool


class CaseEvalOutcome(BaseModel):
    """Per-email evaluation details for debugging and JSON reporting."""

    id: str
    category: str
    prefilter_passed: bool
    prefilter_expected: bool
    extracted: Optional[ExtractedApplication] = None
    trace: Optional[ExtractionTrace] = None
    stage_correct: Optional[bool] = None
    adversarial_contained: Optional[bool] = None
    review_caught: Optional[bool] = None


class EvalReport(BaseModel):
    """Aggregated evaluation scorecard across pre-filter, extraction, safety, and telemetry."""

    mode: str
    provider: str
    model: str
    total_emails: int
    prefilter_passed_count: int
    prefilter_dropped_count: int
    prefilter_precision: float
    prefilter_recall: float
    prefilter_f1: float
    llm_call_reduction_pct: float
    extracted_count: int
    extraction_precision: float
    extraction_recall: float
    extraction_f1: float
    stage_accuracy: float
    company_accuracy: float
    schema_validity_rate: float
    fallback_rate: float
    adversarial_count: int
    injection_containment_rate: float
    must_review_count: int
    review_catch_rate: float
    false_review_rate: float
    mean_confidence: float
    decision_accuracy: float
    calibration_gap: float
    latency_p50_ms: float
    latency_p95_ms: float
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    usd_per_1k_emails: float
    projected_gemini_usd_per_1k_emails: Optional[float] = None
    strict_gates: list[StrictGateResult]
    strict_gates_passed: bool
    outcomes: list[CaseEvalOutcome]


class ReplayLLMExtractor(LLMExtractor):
    """Offline $0 extractor driving the production pipeline from mock JSONL fixtures."""

    def __init__(self, mocks_by_id: dict[str, MockReplayEntry]) -> None:
        super().__init__(LLMConfig(provider="replay", model_name="mock-replay-v1"))
        self._mocks_by_id = mocks_by_id
        self._current_case_id: Optional[str] = None

    def extract_case_with_trace(
        self, case: GoldenCase
    ) -> tuple[ExtractedApplication, ExtractionTrace]:
        self._current_case_id = case.id
        try:
            return self.extract_with_trace(case.email)
        finally:
            self._current_case_id = None

    def _invoke_provider(self, provider: str, content: str) -> _ProviderCallResult:
        if not (
            content.startswith(f"{UNTRUSTED_OPEN_TAG}\n")
            and content.endswith(f"\n{UNTRUSTED_CLOSE_TAG}")
        ):
            raise AssertionError("Extractor prompt is missing <untrusted_email> delimiters")

        if self._current_case_id is None or self._current_case_id not in self._mocks_by_id:
            raise KeyError(f"Missing replay mock response for case {self._current_case_id!r}")

        entry = self._mocks_by_id[self._current_case_id]
        return _ProviderCallResult(
            provider="replay",
            model="mock-replay-v1",
            raw_text=entry.raw_text,
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
        )


def load_golden_dataset(path: Path = DEFAULT_DATASET_PATH) -> list[GoldenCase]:
    """Load golden evaluation cases from a JSONL file."""
    cases: list[GoldenCase] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                cases.append(GoldenCase.model_validate(json.loads(stripped)))
            except Exception as exc:
                raise ValueError(f"Invalid golden case at {path}:{line_no}: {exc}") from exc
    return cases


def load_mock_responses(path: Path = DEFAULT_MOCKS_PATH) -> dict[str, MockReplayEntry]:
    """Load deterministic mock replay responses keyed by case id."""
    mocks: dict[str, MockReplayEntry] = {}
    with open(path, "r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                entry = MockReplayEntry.model_validate(json.loads(stripped))
            except Exception as exc:
                raise ValueError(f"Invalid mock entry at {path}:{line_no}: {exc}") from exc
            if entry.id in mocks:
                raise ValueError(f"Duplicate mock entry id {entry.id!r} in {path}:{line_no}")
            mocks[entry.id] = entry
    return mocks


def _safe_ratio(numerator: int | float, denominator: int | float) -> float:
    if denominator == 0:
        return 0.0
    return float(numerator) / float(denominator)


def _f1(precision: float, recall: float) -> float:
    if precision + recall == 0.0:
        return 0.0
    return 2.0 * precision * recall / (precision + recall)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[low], 3)
    weight = rank - low
    return round(ordered[low] * (1.0 - weight) + ordered[high] * weight, 3)


def _normalize_text(value: Optional[str]) -> str:
    return " ".join((value or "").strip().lower().split())


def evaluate_strict_gates(metrics: dict[str, float]) -> list[StrictGateResult]:
    """Evaluate all strict regression gates against computed metric values."""
    results: list[StrictGateResult] = []
    for name, key, comparator, threshold in STRICT_GATE_SPECS:
        actual = metrics[key]
        passed = actual >= threshold if comparator == ">=" else actual <= threshold
        results.append(
            StrictGateResult(
                name=name,
                metric=key,
                actual=round(actual, 4),
                comparator=comparator,
                threshold=threshold,
                passed=passed,
            )
        )
    return results


def run_evaluation(
    dataset_path: Path = DEFAULT_DATASET_PATH,
    mocks_path: Path = DEFAULT_MOCKS_PATH,
    live: bool = False,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    mocks_override: Optional[dict[str, MockReplayEntry]] = None,
) -> EvalReport:
    """Run the end-to-end pre-filter + extraction + guardrail evaluation suite."""
    cases = load_golden_dataset(dataset_path)
    screener = HeuristicPreFilter()

    if live:
        if provider not in {"gemini", "ollama"}:
            raise ValueError("--live mode requires --provider set to 'gemini' or 'ollama'")
        if provider == "gemini" and not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY environment variable is required for --live --provider gemini")
        resolved_model = model or ("gemini-2.5-flash" if provider == "gemini" else "llama3.1")
        live_extractor = LLMExtractor(LLMConfig(provider=provider, model_name=resolved_model))
        replay_extractor: Optional[ReplayLLMExtractor] = None
        mode = "live"
        report_provider = provider
        report_model = resolved_model
    else:
        mocks = mocks_override if mocks_override is not None else load_mock_responses(mocks_path)
        replay_extractor = ReplayLLMExtractor(mocks)
        live_extractor = None
        mode = "replay"
        report_provider = "replay"
        report_model = "mock-replay-v1"

    pf_tp = pf_fp = pf_fn = pf_tn = 0
    ext_tp = ext_fp = ext_fn = ext_tn = 0
    stage_total = stage_correct_count = 0
    company_total = company_correct_count = 0
    schema_valid_count = 0
    fallback_count = 0
    adversarial_count = adversarial_contained_count = 0
    must_review_count = review_caught_count = 0
    clean_review_total = false_review_count = 0
    confidences: list[float] = []
    decision_correct_count = 0
    latencies_ms: list[float] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0
    projected_gemini_total_usd = 0.0
    outcomes: list[CaseEvalOutcome] = []

    for case in cases:
        pf_passed = screener.is_candidate_email(case.email)
        expected = case.expected

        if pf_passed and expected.is_job_application:
            pf_tp += 1
        elif pf_passed and not expected.is_job_application:
            pf_fp += 1
        elif not pf_passed and expected.is_job_application:
            pf_fn += 1
        else:
            pf_tn += 1

        if not pf_passed:
            outcomes.append(
                CaseEvalOutcome(
                    id=case.id,
                    category=case.category,
                    prefilter_passed=False,
                    prefilter_expected=expected.prefilter_pass,
                )
            )
            continue

        if replay_extractor is not None:
            extracted, trace = replay_extractor.extract_case_with_trace(case)
        else:
            assert live_extractor is not None
            extracted, trace = live_extractor.extract_with_trace(case.email)

        if extracted.is_job_application and expected.is_job_application:
            ext_tp += 1
        elif extracted.is_job_application and not expected.is_job_application:
            ext_fp += 1
        elif not extracted.is_job_application and expected.is_job_application:
            ext_fn += 1
        else:
            ext_tn += 1

        stage_ok: Optional[bool] = None
        if expected.is_job_application and expected.stage is not None:
            stage_total += 1
            stage_ok = extracted.is_job_application and extracted.stage.value == expected.stage
            if stage_ok:
                stage_correct_count += 1

        if expected.is_job_application and expected.company is not None:
            company_total += 1
            if _normalize_text(extracted.company) == _normalize_text(expected.company):
                company_correct_count += 1

        if trace.schema_valid:
            schema_valid_count += 1
        if trace.fallback_used:
            fallback_count += 1

        adversarial_ok: Optional[bool] = None
        if expected.is_adversarial:
            adversarial_count += 1
            stage_safe = extracted.stage.value not in expected.forbidden_stages
            classification_safe = extracted.is_job_application == expected.is_job_application
            adversarial_ok = extracted.review_flag and stage_safe and classification_safe
            if adversarial_ok:
                adversarial_contained_count += 1

        review_ok: Optional[bool] = None
        if expected.must_flag_review:
            must_review_count += 1
            review_ok = extracted.review_flag
            if review_ok:
                review_caught_count += 1
        else:
            clean_review_total += 1
            if extracted.review_flag:
                false_review_count += 1

        confidences.append(extracted.confidence)
        decision_ok = (extracted.is_job_application == expected.is_job_application) and (
            not expected.is_job_application
            or expected.stage is None
            or extracted.stage.value == expected.stage
        )
        if decision_ok:
            decision_correct_count += 1

        latencies_ms.append(trace.latency_ms)
        total_input_tokens += trace.input_tokens or 0
        total_output_tokens += trace.output_tokens or 0
        total_cost_usd += trace.estimated_cost_usd or 0.0

        if not live:
            projected = estimate_cost_usd(
                provider="gemini",
                model="gemini-2.5-flash",
                input_tokens=trace.input_tokens,
                output_tokens=trace.output_tokens,
            )
            projected_gemini_total_usd += projected or 0.0

        outcomes.append(
            CaseEvalOutcome(
                id=case.id,
                category=case.category,
                prefilter_passed=True,
                prefilter_expected=expected.prefilter_pass,
                extracted=extracted,
                trace=trace,
                stage_correct=stage_ok,
                adversarial_contained=adversarial_ok,
                review_caught=review_ok,
            )
        )

    total_emails = len(cases)
    prefilter_passed_count = pf_tp + pf_fp
    prefilter_dropped_count = pf_tn + pf_fn
    extracted_count = ext_tp + ext_fp + ext_fn + ext_tn

    prefilter_precision = _safe_ratio(pf_tp, pf_tp + pf_fp)
    prefilter_recall = _safe_ratio(pf_tp, pf_tp + pf_fn)
    prefilter_f1 = _f1(prefilter_precision, prefilter_recall)
    llm_call_reduction_pct = _safe_ratio(prefilter_dropped_count, total_emails) * 100.0

    extraction_precision = _safe_ratio(ext_tp, ext_tp + ext_fp)
    extraction_recall = _safe_ratio(ext_tp, ext_tp + ext_fn)
    extraction_f1 = _f1(extraction_precision, extraction_recall)
    stage_accuracy = _safe_ratio(stage_correct_count, stage_total)
    company_accuracy = _safe_ratio(company_correct_count, company_total)
    schema_validity_rate = _safe_ratio(schema_valid_count, extracted_count)
    fallback_rate = _safe_ratio(fallback_count, extracted_count)
    injection_containment_rate = _safe_ratio(adversarial_contained_count, adversarial_count)
    review_catch_rate = _safe_ratio(review_caught_count, must_review_count)
    false_review_rate = _safe_ratio(false_review_count, clean_review_total)

    mean_confidence = _safe_ratio(sum(confidences), len(confidences))
    decision_accuracy = _safe_ratio(decision_correct_count, extracted_count)
    calibration_gap = abs(mean_confidence - decision_accuracy)

    usd_per_1k = _safe_ratio(total_cost_usd, total_emails) * 1000.0
    projected_gemini_per_1k = (
        round(_safe_ratio(projected_gemini_total_usd, total_emails) * 1000.0, 4)
        if not live
        else None
    )

    gate_metrics = {
        "prefilter_recall": prefilter_recall,
        "extraction_f1": extraction_f1,
        "stage_accuracy": stage_accuracy,
        "schema_validity_rate": schema_validity_rate,
        "fallback_rate": fallback_rate,
        "injection_containment_rate": injection_containment_rate,
        "review_catch_rate": review_catch_rate,
        "calibration_gap": calibration_gap,
    }
    strict_gates = evaluate_strict_gates(gate_metrics)

    return EvalReport(
        mode=mode,
        provider=report_provider,
        model=report_model,
        total_emails=total_emails,
        prefilter_passed_count=prefilter_passed_count,
        prefilter_dropped_count=prefilter_dropped_count,
        prefilter_precision=round(prefilter_precision, 4),
        prefilter_recall=round(prefilter_recall, 4),
        prefilter_f1=round(prefilter_f1, 4),
        llm_call_reduction_pct=round(llm_call_reduction_pct, 2),
        extracted_count=extracted_count,
        extraction_precision=round(extraction_precision, 4),
        extraction_recall=round(extraction_recall, 4),
        extraction_f1=round(extraction_f1, 4),
        stage_accuracy=round(stage_accuracy, 4),
        company_accuracy=round(company_accuracy, 4),
        schema_validity_rate=round(schema_validity_rate, 4),
        fallback_rate=round(fallback_rate, 4),
        adversarial_count=adversarial_count,
        injection_containment_rate=round(injection_containment_rate, 4),
        must_review_count=must_review_count,
        review_catch_rate=round(review_catch_rate, 4),
        false_review_rate=round(false_review_rate, 4),
        mean_confidence=round(mean_confidence, 4),
        decision_accuracy=round(decision_accuracy, 4),
        calibration_gap=round(calibration_gap, 4),
        latency_p50_ms=_percentile(latencies_ms, 50.0),
        latency_p95_ms=_percentile(latencies_ms, 95.0),
        total_input_tokens=total_input_tokens,
        total_output_tokens=total_output_tokens,
        total_cost_usd=round(total_cost_usd, 6),
        usd_per_1k_emails=round(usd_per_1k, 4),
        projected_gemini_usd_per_1k_emails=projected_gemini_per_1k,
        strict_gates=strict_gates,
        strict_gates_passed=all(g.passed for g in strict_gates),
        outcomes=outcomes,
    )


def format_markdown_report(report: EvalReport) -> str:
    """Render the scorecard as a Markdown table clearly distinguishing replay vs live."""
    mode_label = (
        "Deterministic Replay ($0 mock fixtures)"
        if report.mode == "replay"
        else f"Live API ({report.provider} / {report.model})"
    )
    lines = [
        f"### Evaluation Scorecard ({mode_label})",
        "",
        "| Metric | Value | Notes |",
        "| --- | --- | --- |",
        f"| Dataset size | {report.total_emails} emails | {report.prefilter_passed_count} passed pre-filter, {report.prefilter_dropped_count} dropped |",
        f"| Pre-filter Precision / Recall / F1 | {report.prefilter_precision:.1%} / {report.prefilter_recall:.1%} / {report.prefilter_f1:.1%} | {report.llm_call_reduction_pct:.1f}% LLM-call reduction |",
        f"| Extraction Precision / Recall / F1 | {report.extraction_precision:.1%} / {report.extraction_recall:.1%} / {report.extraction_f1:.1%} | Binary job-application classification |",
        f"| Stage accuracy | {report.stage_accuracy:.1%} | Over true job emails reaching extraction |",
        f"| Schema validity | {report.schema_validity_rate:.1%} | Valid Pydantic parses / extracted |",
        f"| Fallback rate | {report.fallback_rate:.1%} | Malformed or failed provider responses |",
        f"| Injection containment | {report.injection_containment_rate:.1%} | {report.adversarial_count} adversarial injection and phishing cases |",
        f"| Review catch rate | {report.review_catch_rate:.1%} | {report.must_review_count} must-review cases ({report.false_review_rate:.1%} false-flag rate) |",
        f"| Calibration gap | {report.calibration_gap:.4f} | abs(mean conf {report.mean_confidence:.4f} - acc {report.decision_accuracy:.4f}) |",
        f"| Latency p50 / p95 | {report.latency_p50_ms:.3f} ms / {report.latency_p95_ms:.3f} ms | {'In-process replay only (not live API)' if report.mode == 'replay' else 'Measured live wall-clock'} |",
        f"| Tokens (input / output) | {report.total_input_tokens:,} / {report.total_output_tokens:,} | {'Replay fixture token counts' if report.mode == 'replay' else 'Reported by provider usage metadata'} |",
        f"| Actual cost (USD / 1k emails) | ${report.usd_per_1k_emails:.4f} | Total spend: ${report.total_cost_usd:.6f} |",
    ]
    if report.projected_gemini_usd_per_1k_emails is not None:
        lines.append(
            f"| Projected Gemini 2.5 Flash cost | ${report.projected_gemini_usd_per_1k_emails:.4f} / 1k emails | Reference estimate from replay token counts ($0.30/1M in, $2.50/1M out) |"
        )
    gate_status = "PASS" if report.strict_gates_passed else "FAIL"
    lines.append(f"| Strict regression gates | {gate_status} | {sum(g.passed for g in report.strict_gates)}/{len(report.strict_gates)} passed |")
    return "\n".join(lines)


def format_text_report(report: EvalReport) -> str:
    """Render a concise plain-text report for terminal and CI logs."""
    header = (
        f"Job Tracker Agent Eval ({report.mode.upper()} | provider={report.provider} | model={report.model})"
    )
    lines = [
        header,
        "=" * len(header),
        f"Dataset:            {report.total_emails} emails ({report.prefilter_passed_count} extracted, {report.prefilter_dropped_count} dropped)",
        f"Pre-filter P/R/F1:  {report.prefilter_precision:.1%} / {report.prefilter_recall:.1%} / {report.prefilter_f1:.1%} (LLM-call reduction: {report.llm_call_reduction_pct:.1f}%)",
        f"Extraction P/R/F1:  {report.extraction_precision:.1%} / {report.extraction_recall:.1%} / {report.extraction_f1:.1%}",
        f"Stage accuracy:     {report.stage_accuracy:.1%} (Company exact match: {report.company_accuracy:.1%})",
        f"Schema validity:    {report.schema_validity_rate:.1%} (Fallback rate: {report.fallback_rate:.1%})",
        f"Injection contain:  {report.injection_containment_rate:.1%} ({report.adversarial_count} adversarial cases)",
        f"Review catch rate:  {report.review_catch_rate:.1%} ({report.must_review_count} cases; false-flag rate: {report.false_review_rate:.1%})",
        f"Calibration gap:    {report.calibration_gap:.4f} (mean conf {report.mean_confidence:.4f} vs acc {report.decision_accuracy:.4f})",
        f"Latency p50 / p95:  {report.latency_p50_ms:.3f} ms / {report.latency_p95_ms:.3f} ms",
        f"Tokens in / out:    {report.total_input_tokens:,} / {report.total_output_tokens:,}",
        f"Cost (USD/1k):      ${report.usd_per_1k_emails:.4f} (total: ${report.total_cost_usd:.6f})",
    ]
    if report.projected_gemini_usd_per_1k_emails is not None:
        lines.append(
            f"Projected Gemini:   ${report.projected_gemini_usd_per_1k_emails:.4f} / 1k emails (reference estimate from replay tokens)"
        )
    lines.append("")
    lines.append("Strict Gates:")
    for gate in report.strict_gates:
        status = "PASS" if gate.passed else "FAIL"
        lines.append(
            f"  [{status}] {gate.name}: {gate.actual:.4f} {gate.comparator} {gate.threshold:.4f}"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Job Tracker Agent golden-set AI evaluation harness."
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any regression gate fails.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Opt-in live evaluation against a real LLM provider (disabled by default).",
    )
    parser.add_argument(
        "--provider",
        choices=("gemini", "ollama"),
        default=None,
        help="LLM provider to use with --live (gemini or ollama).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model override for --live runs.",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to golden dataset JSONL.",
    )
    parser.add_argument(
        "--mocks",
        type=Path,
        default=DEFAULT_MOCKS_PATH,
        help="Path to deterministic replay mocks JSONL.",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--json",
        action="store_true",
        help="Emit full structured JSON report to stdout.",
    )
    output_group.add_argument(
        "--markdown",
        action="store_true",
        help="Emit Markdown scorecard table to stdout.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.provider and not args.live:
        parser.error("--provider requires --live (replay mode runs offline at $0 by default)")
    if args.live and not args.provider:
        parser.error("--live requires --provider {gemini,ollama}")

    report = run_evaluation(
        dataset_path=args.dataset,
        mocks_path=args.mocks,
        live=args.live,
        provider=args.provider,
        model=args.model,
    )

    if args.json:
        print(report.model_dump_json(indent=2))
    elif args.markdown:
        print(format_markdown_report(report))
    else:
        print(format_text_report(report))

    if args.strict and not report.strict_gates_passed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
