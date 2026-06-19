from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, NotRequired, TypedDict


@dataclass
class BootstrapContext:
    jenkins_url: str
    jenkins_username: str
    jenkins_api_token: str
    mcp_endpoint: str
    mcp_session_id: str
    subscription_id: str | None = None
    key_vault_name: str | None = None
    secret_name: str | None = None
    vault_uri: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2)


class BuildRecord(TypedDict):
    job: str
    build: int
    status: str
    build_number: NotRequired[int]
    result: NotRequired[str]
    url: NotRequired[str]


class CommitRecord(TypedDict):
    commit_id: str
    message: str
    author: str
    author_email: NotRequired[str]
    timestamp: int | None
    build: NotRequired[int]


class InvestigationRecord(TypedDict):
    job: str
    build: int
    status: str
    root_cause_clues: list[str]
    failure_reason: NotRequired[str]
    detected_errors: NotRequired[list[str]]
    evidence: NotRequired[list[str]]
    analysis_source: NotRequired[str]
    analysis_summary: NotRequired[str]


class RecommendationSummary(TypedDict):
    total_jobs: int
    problem_jobs: int


class RetryPolicyRecord(TypedDict, total=False):
    strategy: str
    initial_delay_seconds: int
    max_delay_seconds: int
    delay_seconds: int


class ActionRuleRecord(TypedDict, total=False):
    error: str
    match_patterns: list[str]
    recommended_action: str
    max_retries: int
    retry_policy: RetryPolicyRecord
    message: str


class ActionExecutionRecord(TypedDict, total=False):
    status: str
    message: str
    trigger_url: str
    queue_url: str
    details: list[str]
    root_cause: str
    notification_recipient: str
    email_status: str
    email_subject: str


class RecommendationRecord(TypedDict):
    action: str
    reason: str
    next_step: str
    summary: RecommendationSummary
    recommendations: NotRequired[list[str]]
    applied_rule: NotRequired[ActionRuleRecord]
    execution: NotRequired[ActionExecutionRecord]