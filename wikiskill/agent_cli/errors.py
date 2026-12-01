"""Sort CLI failures into kinds that say whether waiting helps and whether the whole run must stop.

    kind          meaning                                              retry   stop the run
    auth          not logged in, credentials rejected                  no      yes
    usage_limit   the plan's usage limit (wait for its reset)          no      yes
    billing       no credit, a spend cap set by an owner or admin      no      yes
    cost_cap      the cost cap of this one call was reached            no      yes
    bad_option    the CLI rejected an argument (another version)       no      yes
    old_version   the CLI is too old for the automatic arguments       no      yes
    bad_model     the model name cannot be used                        no      yes
    not_found     the command is not installed                         no      no
    rate_limit    short-term rate limit (HTTP 429)                     yes     no
    overloaded    server-side trouble (5xx, 529), no model capacity    yes     no
    timeout       the call ran longer than allowed                     yes     no
    incomplete    the output stopped before a result                   yes     no
    unknown       anything else                                        yes     no

Structured fields decide first, the wording second - except for usage limits and spend caps: they
arrive as HTTP 429 with the category `rate_limit` (measured: "You've hit your 5-hour limit · resets
5:10am"), so their wording is checked before everything else. Only wording about the plan's limit is a
usage limit; a bare "rate limit reached" is a short-term 429 and is retried. Explicit spend wording ("out of
credits") and a named plan limit ("usage limit", "5-hour limit", "session limit") stay fatal whatever retry hint
or 429 metadata ("error type rate_limit, HTTP 429") follows them.
Generic wording ("exceeded your current quota", "hit your ... limit", "limit will reset", "limit reached ·
resets") is billing or a usage limit only without wording about a short window ("rate limit", "per minute",
"retry after 2 seconds"): "you exceeded your current quota for tokens per minute", "you've hit your requests
per minute limit" and "your rate limit will reset in 12 seconds" pass in seconds. Codex's wording is the one of
codex-rs/protocol/src/error.rs at rust-v0.172.0. Unrecognised failures stay `unknown` and are retried,
as every failure was before this table existed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RETRYABLE = frozenset({"rate_limit", "overloaded", "timeout", "incomplete", "unknown"})
FATAL = frozenset({"auth", "usage_limit", "billing", "cost_cap", "bad_option", "old_version", "bad_model"})
KINDS = RETRYABLE | FATAL | {"not_found"}

# error categories Claude Code puts on assistant events and system/api_retry events
_CATEGORIES = {
    "authentication_failed": "auth", "oauth_org_not_allowed": "auth", "cloud_credential_error": "auth",
    "billing_error": "billing", "account_on_hold": "billing",
    "model_not_found": "bad_model",
    "rate_limit": "rate_limit", "overloaded": "overloaded", "server_error": "overloaded",
}
# checked before _USAGE_LIMIT: workspace credits, spend caps an owner or admin sets, API spend limits
# (OpenAI's insufficient_quota: "You exceeded your current quota, please check your plan and billing details")
_SPEND = re.compile(r"out of credits|spend (?:cap|limit)|check your plan and billing|insufficient_quota"
                    r"|to use codex with your chatgpt plan", re.IGNORECASE)
# the plan's limit by name (also Claude Code's "5-hour limit reached ∙ resets 11am" and "You've hit your session
# limit · resets 1pm (error type rate_limit, HTTP 429)"), whatever retry hint or 429 metadata follows
_USAGE_LIMIT = re.compile(r"usage limit|\d+.?hour limit|(?:session|daily|weekly|monthly|opus|sonnet) limit\b",
                          re.IGNORECASE)
# a limit that passes in seconds or minutes: generic quota or limit wording with it is a short 429
_SHORT_WINDOW = re.compile(r"rate.?limit|too many requests|per (?:second|minute)\b"
                           r"|(?:retry after|resets? in|try again in) \d+(?:\.\d+)? ?(?:ms|s|secs?|seconds?)\b",
                           re.IGNORECASE)
# generic wording: billing or the plan's limit, unless it names a short window
_SPEND_UNLESS_SHORT = re.compile(r"exceeded your current quota", re.IGNORECASE)
_USAGE_UNLESS_SHORT = re.compile(r"hit your [\w\- ]{0,40}limit|limit will reset|limit reached\W{1,5}resets",
                                 re.IGNORECASE)
_WORDING = [(kind, re.compile(pattern, re.IGNORECASE)) for kind, pattern in (
    ("auth", r"not logged in|/login|invalid api key|authenticat|unauthorized|\b40[13]\b|oauth token"),
    ("billing", r"credit balance|billing|payment required|\b402\b"),
    ("bad_model", r"model_not_found|model\b[^.\n]{0,80}\b(?:not supported|not found|does not exist|not available)"
                  r"|invalid model"),
    ("rate_limit", r"\b429\b|rate.?limit|too many requests"),
    ("overloaded", r"overloaded|\b(?:500|502|503|504|529)\b|server error|at capacity|capacity (?:is )?unavailable"
                   r"|high demand"),
)]
_BAD_OPTION = re.compile(r"unknown (?:option|argument)|unexpected argument|unrecognized (?:option|argument)"
                         r"|invalid value [^\n]{0,80} for '?-", re.IGNORECASE)
_SUBTYPES = {"error_max_budget_usd": "cost_cap"}


@dataclass(frozen=True)
class CallError:
    kind: str
    message: str

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE

    @property
    def fatal(self) -> bool:
        return self.kind in FATAL


def classify(message: str, category: str | None = None, status: int | None = None,
             subtype: str | None = None) -> CallError:
    """The kind of a failure a CLI reported in its output (`message` is what it said).

    Fields of another type than expected (a list as `subtype`, ...) count as missing: this never raises."""
    message = message if isinstance(message, str) else ""
    category = category if isinstance(category, str) else None
    subtype = subtype if isinstance(subtype, str) else None
    return CallError(_kind(message, category, status, subtype), message)


def _kind(message: str, category: str | None, status: int | None, subtype: str | None) -> str:
    if subtype in _SUBTYPES:
        return _SUBTYPES[subtype]
    if _SPEND.search(message):
        return "billing"
    if _USAGE_LIMIT.search(message):
        return "usage_limit"
    if not _SHORT_WINDOW.search(message):
        if _SPEND_UNLESS_SHORT.search(message):
            return "billing"
        if _USAGE_UNLESS_SHORT.search(message):
            return "usage_limit"
    if category in _CATEGORIES:
        return _CATEGORIES[category]
    if isinstance(status, int) and not isinstance(status, bool):
        if status in (401, 403):
            return "auth"
        if status == 402:
            return "billing"
        if status == 429:
            return "rate_limit"
        if status >= 500:
            return "overloaded"
    return next((kind for kind, pattern in _WORDING if pattern.search(message)), "unknown")


def classify_exit(returncode: int, stderr: str) -> CallError:
    """The kind of a failure from what the CLI wrote to stderr when it exited with an error."""
    text = stderr.strip()[-2000:]
    if _BAD_OPTION.search(text):
        return CallError("bad_option", text)
    return classify(text)
