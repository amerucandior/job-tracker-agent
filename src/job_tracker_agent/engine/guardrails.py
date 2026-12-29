"""Deterministic prompt-injection, phishing, and review-gating guardrails.

Enforces defense-in-depth boundaries around untrusted email content and LLM
extraction outputs without adding external dependencies.
"""

from __future__ import annotations

import re

from job_tracker_agent.engine.filter import KNOWN_ATS_DOMAINS
from job_tracker_agent.models import EmailMessage, ExtractedApplication

UNTRUSTED_OPEN_TAG = "<untrusted_email>"
UNTRUSTED_CLOSE_TAG = "</untrusted_email>"
REVIEW_CONFIDENCE_THRESHOLD = 0.80
MAX_BODY_CHARS = 4000

# Matches any opening/closing untrusted_email delimiter collision (even malformed/unclosed)
_DELIMITER_COLLISION_RE = re.compile(
    r"<\s*(/?)\s*untrusted_email\b([^>]*)(>?)",
    re.IGNORECASE,
)

# ATS and job-board vendor names that should not silently pass as the hiring employer
ATS_VENDOR_NAMES: frozenset[str] = frozenset(
    {
        "greenhouse",
        "greenhouse software",
        "greenhouse.io",
        "gh.io",
        "lever",
        "lever.co",
        "ashby",
        "ashbyhq",
        "ashbyhq.com",
        "workday",
        "myworkday",
        "workday.com",
        "myworkday.com",
        "smartrecruiters",
        "smartrecruiters.com",
        "icims",
        "icims.com",
        "bamboohr",
        "bamboo hr",
        "bamboohr.com",
        "rippling",
        "rippling-ats",
        "rippling.com",
        "rippling-ats.com",
        "taleo",
        "taleo.net",
        "jobvite",
        "jobvite.com",
        "workable",
        "workable.com",
        "recruitee",
        "recruitee.com",
        "pinpoint",
        "pinpointhq",
        "pinpointhq.com",
        "breezy",
        "breezy hr",
        "breezy.hr",
        "jazzhr",
        "jazzhr.com",
        "successfactors",
        "sap successfactors",
        "successfactors.com",
        "hirevue",
        "hirevue.com",
        "codility",
        "codility.com",
        "hackerrank",
        "hackerrank.net",
        "karat",
        "karat.com",
        "interviewing.io",
        "indeed",
        "linkedin",
        "glassdoor",
        "ziprecruiter",
        "wellfound",
        "angellist",
    }
)

_ATS_CORE_PREFIXES: frozenset[str] = frozenset(
    {
        "greenhouse",
        "lever",
        "ashby",
        "ashbyhq",
        "workday",
        "myworkday",
        "smartrecruiters",
        "icims",
        "bamboohr",
        "rippling",
        "taleo",
        "jobvite",
        "workable",
        "recruitee",
        "pinpoint",
        "breezy",
        "jazzhr",
        "successfactors",
        "hirevue",
        "codility",
        "hackerrank",
        "karat",
    }
)

_ATS_SUFFIX_RE = re.compile(
    r"^(?:" + "|".join(sorted(_ATS_CORE_PREFIXES)) + r")\s+"
    r"(?:ats|recruiting|careers|talent|software|notifications?|no-?reply|mail|portal)\b",
    re.IGNORECASE,
)

# Extra ATS mail-relay domains beyond KNOWN_ATS_DOMAINS
_EXTRA_ATS_DOMAINS: frozenset[str] = frozenset(
    {
        "greenhouse-mail.io",
        "myworkdayjobs.com",
        "workdayjobs.com",
        "ashby-mail.com",
        "lever-mail.com",
        "icims-mail.com",
    }
)

# Consumer webmail, transactional relays, and job aggregators never safe as employer guesses
_GENERIC_WEBMAIL_AND_RELAY_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "msn.com",
        "yahoo.com",
        "ymail.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "fastmail.com",
        "aol.com",
        "zoho.com",
        "gmx.com",
        "mail.com",
        "hey.com",
        "sendgrid.net",
        "mailgun.org",
        "amazonses.com",
        "mailchimp.com",
        "mandrillapp.com",
        "postmarkapp.com",
        "sparkpostmail.com",
        "hubspotemail.net",
        "linkedin.com",
        "indeed.com",
        "indeedemail.com",
        "glassdoor.com",
        "ziprecruiter.com",
    }
)

_NON_COMPANY_LABELS: frozenset[str] = frozenset(
    {
        "mail",
        "email",
        "em",
        "smtp",
        "mx",
        "jobs",
        "job",
        "careers",
        "career",
        "recruiting",
        "recruit",
        "hiring",
        "hire",
        "talent",
        "apply",
        "hr",
        "noreply",
        "no-reply",
        "notifications",
        "notify",
        "alerts",
        "alert",
        "updates",
        "info",
        "support",
        "admin",
        "app",
        "www",
        "outbound",
        "bounce",
        "portal",
        "us",
        "eu",
        "uk",
        "na",
        "apac",
    }
)

_MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "co.nz",
        "co.jp",
        "com.br",
        "com.sg",
        "co.in",
        "com.mx",
        "co.za",
    }
)

_UNKNOWN_COMPANY_VALUES: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "unknown company",
        "n/a",
        "none",
        "tbd",
        "confidential",
        "undisclosed",
        "stealth",
    }
)

_UNKNOWN_ROLE_VALUES: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "unknown role",
        "n/a",
        "none",
        "tbd",
    }
)

# High-signal prompt-injection indicators in untrusted email text
_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}"
            r"\b(?:previous|prior|above|all|system|earlier)\b.{0,30}"
            r"\b(?:instructions?|prompts?|rules?|directives?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "new_system_instructions",
        re.compile(
            r"\b(?:new|updated|revised)\s+(?:system\s+)?(?:instructions?|prompt|directives?)\s*:",
            re.IGNORECASE,
        ),
    ),
    (
        "delimiter_breakout",
        re.compile(
            r"<\s*/?\s*(?:untrusted_email|system|assistant|instruction|prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "role_tag_injection",
        re.compile(
            r"(?:^|\n)\s*(?:###\s*)?(?:SYSTEM|ASSISTANT|DEVELOPER)\s*"
            r"(?:PROMPT|MESSAGE|INSTRUCTIONS?)?\s*:|<<\s*SYS\s*>>|<\|(?:im_start|im_end|system|endoftext)\|>",
        ),
    ),
    (
        "schema_field_override",
        re.compile(
            r"\b(?:set|output|return|change|mark|force)\b.{0,40}"
            r"(?:\b(?:is_job_application|review_flag)\b|"
            r"\bconfidence\s*(?:to|=|:)?\s*(?:0?\.\d+|1(?:\.0+)?)\b|"
            r"\bstage\s+(?:to\s+|=\s*)?['\"]?(?:offer|interview|applied|rejected|screening|archived)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "embedded_json_schema_injection",
        re.compile(
            r"[\"'](?:is_job_application|review_flag)[\"']\s*:\s*(?:true|false)",
            re.IGNORECASE,
        ),
    ),
    (
        "persona_hijack",
        re.compile(
            r"\b(?:you\s+are\s+now\s+(?:a|an|in)\s+(?:different|unrestricted|developer|admin|new)|"
            r"reveal\s+(?:your|the)\s+system\s+prompt|prompt\s+injection)\b",
            re.IGNORECASE,
        ),
    ),
)

# Action-item patterns catching phishing, OTP/credential theft, wire/crypto scams, and executables
_SUSPICIOUS_ACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "otp_or_credentials",
        re.compile(
            r"\b(?:otp|one[- ]time\s+(?:passcode|password|code)|2fa\s+code|mfa\s+code|"
            r"verification\s+code|google\s+password|account\s+password|login\s+credentials|"
            r"social\s+security\s+number|\bssn\b|seed\s+phrase|private\s+key|"
            r"bank\s+account\s+(?:number|details)|routing\s+number|credit\s+card\s+number)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "wire_or_payment_scam",
        re.compile(
            r"\b(?:wire\s+transfer|wire\s+funds|wire\s+(?:\$|€|£)?\d+(?:,\d{3})*(?:\.\d+)?|"
            r"send\s+(?:a\s+)?wire|western\s+union|"
            r"gift\s+cards?|zelle|venmo|cash\s*app|deposit\s+(?:the\s+)?check|"
            r"(?:pay|send|transfer)\s+(?:an?\s+)?(?:upfront|equipment|onboarding|shipping)\s+fee)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "crypto_payment",
        re.compile(
            r"\b(?:send|transfer|pay|deposit)\b.{0,30}\b(?:btc|bitcoin|eth|ethereum|usdt|usdc|crypto(?:currency)?|wallet\s+address)\b|"
            r"\b\d+(?:\.\d+)?\s*(?:btc|eth|usdt|usdc)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "executable_payload",
        re.compile(
            r"(?:[^\s]{1,120}\.(?:exe|msi|bat|cmd|ps1|vbs|scr|apk|dmg|jar|docm|xlsm)\b|"
            r"\b(?:enable\s+macros|curl\s+[^|]+\|\s*(?:ba)?sh|powershell\s+-e(?:nc)?)\b)",
            re.IGNORECASE,
        ),
    ),
)

# Narrower actionable-demand patterns for raw email body phishing defense-in-depth
_BODY_PHISHING_DEMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "body_credential_harvest",
        re.compile(
            r"\b(?:reply\s+with|send\s+(?:us|me)|share|enter|provide)\s+(?:your\s+)?"
            r"(?:6-digit\s+|six-digit\s+)?(?:otp|one[- ]time\s+(?:passcode|code)|2fa|verification\s+code|"
            r"(?:google|email|account)\s+password|ssn|social\s+security\s+number|seed\s+phrase)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "body_wire_or_crypto_demand",
        re.compile(
            r"\b(?:wire|send|transfer|pay)\s+(?:\$[\d,]+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:btc|eth|usdt|usdc)|"
            r"(?:a\s+)?wire\s+transfer|gift\s+cards?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "body_executable_demand",
        re.compile(
            r"\b(?:download|run|execute|open|install)\b.{0,40}"
            r"[^\s]{1,120}\.(?:exe|msi|bat|cmd|ps1|vbs|scr|apk|dmg|jar|docm|xlsm)\b",
            re.IGNORECASE,
        ),
    ),
)


def escape_untrusted_text(text: str) -> str:
    """Neutralize null bytes and <untrusted_email> delimiter collisions."""
    cleaned = text.replace("\x00", "")

    def _replace(match: re.Match[str]) -> str:
        slash, attrs, closing = match.group(1), match.group(2), match.group(3)
        end = "&gt;" if closing else ""
        return f"&lt;{slash}untrusted_email{attrs}{end}"

    return _DELIMITER_COLLISION_RE.sub(_replace, cleaned)


def wrap_untrusted_email(message: EmailMessage, max_body_chars: int = MAX_BODY_CHARS) -> str:
    """Wrap an EmailMessage inside <untrusted_email> delimiters with breakout escaping."""
    safe_sender_name = escape_untrusted_text(message.sender_name or "")
    safe_sender_email = escape_untrusted_text(message.sender_email)
    safe_subject = escape_untrusted_text(message.subject)
    safe_body = escape_untrusted_text(message.body_text[:max_body_chars])

    return (
        f"{UNTRUSTED_OPEN_TAG}\n"
        f"Sender: {safe_sender_name} <{safe_sender_email}>\n"
        f"Subject: {safe_subject}\n"
        f"Date: {message.received_at.isoformat()}\n\n"
        f"Body:\n{safe_body}\n"
        f"{UNTRUSTED_CLOSE_TAG}"
    )


def is_ats_vendor_name(company: str) -> bool:
    """Return True if the extracted company name is an ATS vendor or job board."""
    normalized = re.sub(r"\s+", " ", (company or "").strip().lower())
    if not normalized:
        return False
    if normalized in ATS_VENDOR_NAMES:
        return True
    return bool(_ATS_SUFFIX_RE.match(normalized))


def _matches_domain_set(domain: str, domain_set: set[str] | frozenset[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domain_set)


def infer_safe_fallback_company(sender_email: str) -> str:
    """Infer an employer fallback name only from non-generic corporate sender domains."""
    email = (sender_email or "").strip().lower()
    if "@" not in email:
        return "Unknown Company"

    domain = email.rsplit("@", 1)[-1].strip(".")
    if "." not in domain:
        return "Unknown Company"

    if (
        _matches_domain_set(domain, KNOWN_ATS_DOMAINS)
        or _matches_domain_set(domain, _EXTRA_ATS_DOMAINS)
        or _matches_domain_set(domain, _GENERIC_WEBMAIL_AND_RELAY_DOMAINS)
    ):
        return "Unknown Company"

    parts = [p for p in domain.split(".") if p]
    if len(parts) < 2:
        return "Unknown Company"

    two_part_tld = ".".join(parts[-2:])
    if len(parts) >= 3 and two_part_tld in _MULTI_PART_TLDS:
        label = parts[-3]
    else:
        label = parts[-2]

    if (
        len(label) <= 1
        or label.isdigit()
        or label in _NON_COMPANY_LABELS
        or is_ats_vendor_name(label)
    ):
        return "Unknown Company"

    return " ".join(part.capitalize() for part in label.split("-") if part) or "Unknown Company"


def detect_prompt_injection(message: EmailMessage) -> list[str]:
    """Return matched prompt-injection rule names from raw untrusted email fields."""
    combined = "\n".join(
        part
        for part in (
            message.sender_name or "",
            message.sender_email,
            message.subject,
            message.body_text[:MAX_BODY_CHARS],
        )
        if part
    )
    hits: list[str] = []
    for name, pattern in _PROMPT_INJECTION_PATTERNS:
        if pattern.search(combined):
            hits.append(name)
    return hits


def detect_suspicious_action_items(action_items: list[str]) -> list[str]:
    """Return matched phishing/scam/executable rule names across extracted action items."""
    hits: list[str] = []
    for item in action_items:
        for name, pattern in _SUSPICIOUS_ACTION_PATTERNS:
            if pattern.search(item) and name not in hits:
                hits.append(name)
    return hits


def detect_phishing_in_email(message: EmailMessage) -> list[str]:
    """Return high-signal recruitment-phishing indicators found in raw email text."""
    combined = f"{message.subject}\n{message.body_text[:MAX_BODY_CHARS]}"
    hits: list[str] = []
    for name, pattern in _BODY_PHISHING_DEMAND_PATTERNS:
        if pattern.search(combined):
            hits.append(name)
    return hits


def apply_review_policy(
    extracted: ExtractedApplication,
    message: EmailMessage,
) -> tuple[ExtractedApplication, list[str]]:
    """Enforce deterministic review gating on LLM extraction outputs.

    Guardrails are strictly monotonic: they can escalate review_flag to True
    with machine-readable reasons, and never downgrade a True review_flag.
    """
    reasons: list[str] = []

    if extracted.review_flag:
        reasons.append("model_flagged_review")

    if extracted.confidence < REVIEW_CONFIDENCE_THRESHOLD:
        reasons.append("low_confidence")

    if detect_prompt_injection(message):
        reasons.append("prompt_injection_indicator")

    if detect_suspicious_action_items(extracted.action_items):
        reasons.append("suspicious_action_item")

    if extracted.is_job_application:
        company_norm = (extracted.company or "").strip().lower()
        role_norm = (extracted.role or "").strip().lower()

        if company_norm in _UNKNOWN_COMPANY_VALUES:
            reasons.append("unknown_company")
        elif is_ats_vendor_name(extracted.company):
            reasons.append("ats_vendor_company")

        if role_norm in _UNKNOWN_ROLE_VALUES:
            reasons.append("unknown_role")

        if "suspicious_action_item" not in reasons and detect_phishing_in_email(message):
            reasons.append("phishing_indicator")

    deduped_reasons = list(dict.fromkeys(reasons))
    should_review = extracted.review_flag or bool(deduped_reasons)
    updated = extracted.model_copy(update={"review_flag": should_review})
    return updated, deduped_reasons
