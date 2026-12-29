# Golden-Set Evaluation Harness, Guardrails, and Extraction Telemetry

## Decision

We harden the LLM extraction boundary with deterministic guardrails (`src/job_tracker_agent/engine/guardrails.py`), add per-call telemetry via `ExtractionTrace` in `LLMExtractor.extract_with_trace()`, maintain a 40-email synthetic golden dataset (`evals/golden_dataset.jsonl`) with deterministic `$0` replay mocks (`evals/mock_responses.jsonl`), and enforce regression thresholds in SHA-pinned GitHub Actions CI (`.github/workflows/ci.yml`).

## Rationale

Previously, raw email headers and bodies were concatenated directly into the LLM prompt without untrusted-data delimiters, `review_flag` relied solely on model self-reporting, token usage and latency metadata from provider responses were discarded, fallback error extraction guessed company names from raw domain prefixes (producing names like `Greenhouse` or `Gmail`), and no automated regression suite ran on commits.

Separating safety policy and telemetry from provider calls fixes these gaps with zero new dependencies:

1. **Prompt-injection delimiting**: `wrap_untrusted_email()` escapes `<untrusted_email>` delimiter collisions across sender name, sender address, subject, and body before wrapping email text inside `<untrusted_email>...</untrusted_email>`. `SYSTEM_PROMPT` instructs the model to treat enclosed content strictly as data.
2. **Deterministic, monotonic review policy**: `apply_review_policy()` always escalates `review_flag = True` with machine-readable `review_reasons` when `confidence < 0.80`, when a job application resolves to an ATS vendor or `Unknown Company`/`Unknown Role`, when action items or body demands match phishing/OTP/wire/crypto/executable patterns, or when raw email fields contain prompt-injection indicators. It never clears a `True` flag set by the model.
3. **Safe fallback hygiene**: `_fallback_error_extraction()` uses `infer_safe_fallback_company()` to return `Unknown Company` for ATS, webmail, and transactional relay domains rather than guessing misleading vendor names.
4. **Provider-agnostic telemetry**: `extract_with_trace()` captures latency, schema validity, fallback status, review reasons, and token counts from Gemini `usageMetadata`, Ollama eval counts, and OpenAI-compatible `usage` payloads while preserving the default Gemini model (`gemini-2.5-flash`) and keeping `extract()` backward compatible.
5. **Zero-cost CI regression gating**: `evals/run_eval.py` defaults to deterministic `$0` replay through the real production pre-filter, prompt wrapper, parser, fallback path, and review policy, including intentionally flawed mock responses to prove guardrails catch model mistakes. Live evaluation (`--live --provider gemini|ollama`) is strictly opt-in so CI remains fast, reproducible, and free of API secrets.

## Consequences

- Every push and pull request runs `uv sync --locked`, `uv run pytest`, and `uv run python -m evals.run_eval --strict` on pinned GitHub Actions commit SHAs with read-only repository permissions.
- Adding or modifying pre-filter heuristics, prompts, schemas, or review rules requires updating the golden set or mocks and keeping all strict regression gates green.
- Replay metrics measure deterministic pipeline behavior and guardrail containment rather than live LLM accuracy; live provider quality must be measured explicitly via `--live --provider ollama|gemini`.
