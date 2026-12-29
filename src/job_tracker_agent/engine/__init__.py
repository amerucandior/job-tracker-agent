"""Engine package containing heuristics, guardrails, and LLM extraction logic."""

from job_tracker_agent.engine.extractor import ExtractionTrace, LLMExtractor
from job_tracker_agent.engine.filter import HeuristicPreFilter
from job_tracker_agent.engine.guardrails import (
    REVIEW_CONFIDENCE_THRESHOLD,
    apply_review_policy,
    infer_safe_fallback_company,
    wrap_untrusted_email,
)

__all__ = [
    "ExtractionTrace",
    "HeuristicPreFilter",
    "LLMExtractor",
    "REVIEW_CONFIDENCE_THRESHOLD",
    "apply_review_policy",
    "infer_safe_fallback_company",
    "wrap_untrusted_email",
]
