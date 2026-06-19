from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib import error, request

from bootstrap import call_jenkins_mcp_with_context, extract_mcp_result
from models import ActionExecutionRecord, ActionRuleRecord, BootstrapContext, BuildRecord, CommitRecord, InvestigationRecord, RecommendationRecord


WORKSPACE_DIR = Path(__file__).resolve().parent
ERRORS_LIST_PATH = WORKSPACE_DIR / "errors_list.json"
NOTIFICATION_RECIPIENT = os.environ.get("JENKINS_NOTIFICATION_RECIPIENT", "ajay.kakumanu@gmail.com").strip() or "ajay.kakumanu@gmail.com"
OUTLOOK_NOTIFICATION_MODE = os.environ.get("JENKINS_OUTLOOK_MODE", "send").strip().lower() or "send"


def run(
    context: BootstrapContext,
    builds: list[BuildRecord],
    investigations: list[InvestigationRecord],
) -> RecommendationRecord:
    if not investigations:
        return {
            "action": "notify",
            "reason": "No failed or unstable jobs were detected.",
            "next_step": "Continue routine monitoring.",
            "summary": {
                "total_jobs": len(builds),
                "problem_jobs": 0,
            },
            "recommendations": ["No immediate action required. Continue routine monitoring."],
        }

    primary_investigation = _select_primary_investigation(investigations)
    detected_errors = primary_investigation.get("detected_errors", [])
    applied_rule = _build_applied_rule(primary_investigation)
    action = str(applied_rule.get("recommended_action") or "escalate")
    mcp_recommendations = _fetch_mcp_recommendations(context, primary_investigation["job"])
    reason = _build_reason(primary_investigation, applied_rule)
    next_step = _build_next_step(action, primary_investigation, applied_rule, mcp_recommendations)
    execution = ActionExecutor(context, primary_investigation).execute(action)

    return {
        "action": action,
        "reason": reason,
        "next_step": next_step,
        "summary": {
            "total_jobs": len(builds),
            "problem_jobs": len(investigations),
        },
        "recommendations": _build_recommendations(action, detected_errors, applied_rule, mcp_recommendations, execution),
        "applied_rule": applied_rule,
        "execution": execution,
    }


def _select_primary_investigation(investigations: list[InvestigationRecord]) -> InvestigationRecord:
    ranked = sorted(
        investigations,
        key=lambda item: (
            1 if item["status"] == "FAILURE" else 0,
            len(item.get("detected_errors", [])),
            item["build"],
        ),
        reverse=True,
    )
    return ranked[0]


def _build_applied_rule(investigation: InvestigationRecord) -> ActionRuleRecord:
    detected_errors = investigation.get("detected_errors") or []
    error_rules = _load_error_rules()
    for error_name in detected_errors:
        for rule in error_rules:
            if rule.get("error") == error_name:
                return rule
    primary_error = detected_errors[0] if detected_errors else "unknown_failure"
    if primary_error == "llm_compile_failure":
        return {
            "error": primary_error,
            "recommended_action": "search_github_commits",
            "message": str(investigation.get("analysis_summary") or "Review recent commits for compile or test regressions."),
        }
    if primary_error == "llm_recent_change_regression":
        return {
            "error": primary_error,
            "recommended_action": "compare_last_successful_run",
            "message": str(investigation.get("analysis_summary") or "Compare the failed build with the last successful run."),
        }
    return {
        "error": primary_error,
        "recommended_action": "escalate",
        "message": str(investigation.get("analysis_summary") or investigation.get("failure_reason") or "Collect more logs and escalate to the owning team."),
    }


def _load_error_rules() -> list[ActionRuleRecord]:
    raw = json.loads(ERRORS_LIST_PATH.read_text(encoding="utf-8"))
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict) and isinstance(rule.get("error"), str)]


def _fetch_mcp_recommendations(
    context: BootstrapContext,
    job_name: str,
) -> list[str]:
    response = call_jenkins_mcp_with_context(
        context,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "getJob",
                "arguments": {
                    "jobFullName": job_name,
                    "tree": "fullName,color,lastBuild[number,result],healthReport[description,score]",
                },
            },
        },
    )
    result = extract_mcp_result(response)
    if isinstance(result, dict):
        health_report = result.get("healthReport")
        if isinstance(health_report, list):
            report_lines = [
                str(item.get("description")).strip()
                for item in health_report
                if isinstance(item, dict) and isinstance(item.get("description"), str) and item.get("description").strip()
            ]
            if report_lines:
                return report_lines[:2]
        for key in ("recommendations", "next_steps", "actions"):
            value = result.get(key)
            if isinstance(value, list):
                return [str(item) for item in value if str(item).strip()]
            if isinstance(value, str) and value.strip():
                return [value.strip()]
    return []


def _build_reason(investigation: InvestigationRecord, applied_rule: ActionRuleRecord) -> str:
    detected_errors = investigation.get("detected_errors", [])
    if detected_errors:
        primary_error = detected_errors[0].replace("_", " ")
        if investigation.get("analysis_source") == "llm_fallback":
            return str(investigation.get("analysis_summary") or f"Fallback analysis suggests {primary_error}.")
        if applied_rule.get("recommended_action") == "retry":
            return f"Transient {primary_error} detected."
        return f"Non-retryable {primary_error} detected."
    return investigation.get("failure_reason", "Unable to determine the main cause.")


def _build_next_step(
    action: str,
    investigation: InvestigationRecord,
    applied_rule: ActionRuleRecord,
    mcp_recommendations: list[str],
) -> str:
    if action == "retry":
        return f"Rerun the job '{investigation['job']}' after confirming the transient condition has cleared."
    if action == "search_github_commits":
        return f"Review the recent commits associated with job '{investigation['job']}' before rerunning the pipeline."
    if action == "compare_last_successful_run":
        return f"Compare build #{investigation['build']} with the last successful build for job '{investigation['job']}'."
    if isinstance(applied_rule.get("message"), str) and applied_rule["message"].strip():
        return applied_rule["message"].strip()
    if mcp_recommendations:
        return mcp_recommendations[0]
    return f"Escalate job '{investigation['job']}' with the captured evidence and suspected commits."


def _build_recommendations(
    action: str,
    detected_errors: list[str],
    applied_rule: ActionRuleRecord,
    mcp_recommendations: list[str],
    execution: ActionExecutionRecord,
) -> list[str]:
    recommendations: list[str] = []
    if detected_errors:
        recommendations.append(f"Detected errors: {', '.join(detected_errors)}")
    analysis_summary = execution.get("details") or []
    if isinstance(applied_rule.get("message"), str) and applied_rule["message"].strip():
        recommendations.append(applied_rule["message"].strip())
    recommendations.append("Rerun the job" if action == "retry" else f"Execute action: {action}")
    if execution.get("message"):
        recommendations.append(execution["message"])
    recommendations.extend(analysis_summary)
    recommendations.extend(mcp_recommendations)
    return recommendations


class ActionExecutor:
    def __init__(self, context: BootstrapContext, investigation: InvestigationRecord) -> None:
        self.context = context
        self.investigation = investigation

    def execute(self, action: str) -> ActionExecutionRecord:
        handler = getattr(self, f"_handle_{action}", None)
        if handler is None:
            return self._handle_unknown(action)
        return handler()

    def _handle_retry(self) -> ActionExecutionRecord:
        return self._handle_retrigger()

    def _handle_retrigger(self) -> ActionExecutionRecord:
        return _trigger_job_retry(self.context, self.investigation["job"])

    def _handle_check_credentials(self) -> ActionExecutionRecord:
        return self._handle_check_auth_errors()

    def _handle_check_auth_errors(self) -> ActionExecutionRecord:
        root_cause = self._build_root_cause_summary(
            "Authentication or authorization failure detected in the Jenkins job or an upstream dependency."
        )
        execution: ActionExecutionRecord = {
            "status": "manual",
            "message": "Verify credentials, tokens, and permissions before any rerun.",
            "root_cause": root_cause,
            "notification_recipient": NOTIFICATION_RECIPIENT,
            "details": self._build_notification_details(root_cause, [
                "Check Jenkins credentials configured for the job.",
                "Verify upstream tokens or service-account permissions.",
            ], NOTIFICATION_RECIPIENT),
        }
        return self._attach_email_notification(
            execution,
            subject_prefix="Auth Check Required",
        )

    def _handle_cleanup_workspace(self) -> ActionExecutionRecord:
        return self._handle_check_cleanup_diskspace()

    def _handle_check_cleanup_diskspace(self) -> ActionExecutionRecord:
        root_cause = self._build_root_cause_summary(
            "Disk space pressure was detected on the Jenkins agent workspace or build node."
        )
        execution: ActionExecutionRecord = {
            "status": "manual",
            "message": "Workspace cleanup must be completed on the Jenkins agent before rerunning the job.",
            "root_cause": root_cause,
            "notification_recipient": NOTIFICATION_RECIPIENT,
            "details": self._build_notification_details(root_cause, [
                "Free disk space on the affected Jenkins agent.",
                "Clean the workspace or stale artifacts before retrying.",
            ], NOTIFICATION_RECIPIENT),
        }
        return self._attach_email_notification(
            execution,
            subject_prefix="Disk Cleanup Required",
        )

    def _handle_search_github_commits(self) -> ActionExecutionRecord:
        action_context = _build_action_context(self.context, self.investigation)
        suspected_commits = action_context["suspected_commits"]
        notification_recipient = self._resolve_notification_recipient(suspected_commits)
        root_cause = self._root_cause_from_commits(suspected_commits)
        if not suspected_commits:
            return {
                "status": "manual",
                "message": "No suspected commits were available. Review the repository history around the failed build manually.",
                "root_cause": self._build_root_cause_summary(
                    "Recent code or test changes are suspected, but no commit metadata was available from Jenkins."
                ),
                "notification_recipient": notification_recipient,
            }
        details = self._build_notification_details(
            root_cause,
            [self._format_commit_detail(commit) for commit in suspected_commits[:3]],
            notification_recipient,
        )
        execution: ActionExecutionRecord = {
            "status": "completed",
            "message": f"Identified the likely root cause and prepared a notification for {notification_recipient}.",
            "root_cause": root_cause,
            "notification_recipient": notification_recipient,
            "details": details,
        }
        return self._attach_email_notification(
            execution,
            subject_prefix="Root Cause Identified",
        )

    def _handle_compare_last_successful_run(self) -> ActionExecutionRecord:
        action_context = _build_action_context(self.context, self.investigation)
        last_successful_build = action_context["last_successful_build"]
        suspected_commits = action_context["suspected_commits"]
        notification_recipient = self._resolve_notification_recipient(suspected_commits)
        root_cause = self._root_cause_from_comparison(last_successful_build, suspected_commits)
        if not isinstance(last_successful_build, int):
            return {
                "status": "manual",
                "message": "No last successful build was available for comparison.",
                "root_cause": self._build_root_cause_summary(
                    "Build-history comparison could not be completed because no last successful build was available."
                ),
                "notification_recipient": notification_recipient,
            }
        details = [
            f"Current build: #{self.investigation['build']}",
            f"Last successful build: #{last_successful_build}",
        ]
        if suspected_commits:
            details.append(f"Recent commits since success: {len(suspected_commits)}")
        details = self._build_notification_details(root_cause, details, notification_recipient)
        execution: ActionExecutionRecord = {
            "status": "completed",
            "message": f"Compared the failed run with the last successful build and prepared a notification for {notification_recipient}.",
            "root_cause": root_cause,
            "notification_recipient": notification_recipient,
            "details": details,
        }
        return self._attach_email_notification(
            execution,
            subject_prefix="Build Comparison Result",
        )

    def _handle_escalate(self) -> ActionExecutionRecord:
        return {
            "status": "manual",
            "message": "Escalate or notify the owning team with the captured evidence.",
        }

    def _handle_notify(self) -> ActionExecutionRecord:
        root_cause = self._build_root_cause_summary(
            "A manual review is required before the job can be retried safely."
        )
        execution: ActionExecutionRecord = {
            "status": "manual",
            "message": f"Notify {NOTIFICATION_RECIPIENT} with the current build evidence.",
            "root_cause": root_cause,
            "notification_recipient": NOTIFICATION_RECIPIENT,
            "details": self._build_notification_details(root_cause, [], NOTIFICATION_RECIPIENT),
        }
        return self._attach_email_notification(
            execution,
            subject_prefix="Manual Review Required",
        )

    def _handle_unknown(self, action: str) -> ActionExecutionRecord:
        return {
            "status": "manual",
            "message": f"No handler is implemented for action '{action}'. Add a new _handle_{action} method to execute it.",
        }

    def _build_root_cause_summary(self, fallback_summary: str) -> str:
        failure_reason = str(self.investigation.get("failure_reason") or "").strip()
        if failure_reason:
            return failure_reason
        clues = self.investigation.get("root_cause_clues", [])
        if clues:
            return str(clues[0]).strip()
        return fallback_summary

    def _root_cause_from_commits(self, suspected_commits: list[CommitRecord]) -> str:
        if suspected_commits:
            primary_commit = suspected_commits[0]
            return (
                f"Likely caused by commit {primary_commit['commit_id'][:12]}: "
                f"{primary_commit['message']}"
            )
        return self._build_root_cause_summary(
            "A compile, code, or test regression is suspected from recent repository changes."
        )

    def _root_cause_from_comparison(
        self,
        last_successful_build: int | None,
        suspected_commits: list[CommitRecord],
    ) -> str:
        if suspected_commits:
            return self._root_cause_from_commits(suspected_commits)
        if isinstance(last_successful_build, int):
            return (
                f"The failure appears after the last successful build #{last_successful_build}, "
                "which suggests a configuration or dependency drift in later runs."
            )
        return self._build_root_cause_summary(
            "Configuration drift is suspected, but there was not enough build history to isolate it."
        )

    def _build_notification_details(
        self,
        root_cause: str,
        extra_details: list[str],
        notification_recipient: str,
    ) -> list[str]:
        notification_details = [
            f"Notify: {notification_recipient}",
            f"Root cause: {root_cause}",
        ]
        notification_details.extend(extra_details)
        return notification_details

    def _resolve_notification_recipient(self, suspected_commits: list[CommitRecord]) -> str:
        for commit in suspected_commits:
            author_email = str(commit.get("author_email") or "").strip()
            if _is_valid_developer_email(author_email):
                return author_email
        return NOTIFICATION_RECIPIENT

    def _format_commit_detail(self, commit: CommitRecord) -> str:
        author_email = str(commit.get("author_email") or "").strip()
        author_suffix = f" ({author_email})" if author_email else ""
        return f"{commit['commit_id'][:12]} {commit['message']} by {commit['author']}{author_suffix}"

    def _attach_email_notification(
        self,
        execution: ActionExecutionRecord,
        subject_prefix: str,
    ) -> ActionExecutionRecord:
        recipient = str(execution.get("notification_recipient") or NOTIFICATION_RECIPIENT)
        root_cause = str(execution.get("root_cause") or self._build_root_cause_summary("No root cause available."))
        subject = f"{subject_prefix}: {self.investigation['job']} #{self.investigation['build']}"
        body = _build_outlook_email_body(self.investigation, execution, root_cause)
        email_result = _send_outlook_email(recipient, subject, body, OUTLOOK_NOTIFICATION_MODE)
        execution["email_status"] = email_result["email_status"]
        execution["email_subject"] = subject
        if email_result.get("message"):
            details = list(execution.get("details") or [])
            details.append(email_result["message"])
            execution["details"] = details
        return execution


def _trigger_job_retry(context: BootstrapContext, job_name: str) -> ActionExecutionRecord:
    trigger_url = _build_job_trigger_url(context.jenkins_url, job_name)
    auth_header = _build_basic_auth_header(context.jenkins_username, context.jenkins_api_token)
    http_request = request.Request(trigger_url, method="POST", headers={"Authorization": auth_header})
    try:
        with request.urlopen(http_request, timeout=30) as response:
            queue_url = response.headers.get("Location", "")
            return {
                "status": "executed",
                "message": f"Triggered a retry for '{job_name}'.",
                "trigger_url": trigger_url,
                "queue_url": queue_url,
            }
    except error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace").strip()
        message = details or f"HTTP {exc.code} while triggering retry for '{job_name}'."
        return {
            "status": "failed",
            "message": message,
            "trigger_url": trigger_url,
        }
    except error.URLError as exc:
        return {
            "status": "failed",
            "message": f"Failed to trigger retry for '{job_name}': {exc.reason}",
            "trigger_url": trigger_url,
        }


def _build_job_trigger_url(jenkins_url: str, job_name: str) -> str:
    path_parts = [segment for segment in job_name.split("/") if segment]
    job_path = "/".join(f"job/{segment}" for segment in path_parts)
    return f"{jenkins_url.rstrip('/')}/{job_path}/build"


def _build_basic_auth_header(username: str, token: str) -> str:
    raw_token = f"{username}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw_token).decode("ascii")


def _build_outlook_email_body(
    investigation: InvestigationRecord,
    execution: ActionExecutionRecord,
    root_cause: str,
) -> str:
    lines = [
        f"Job: {investigation['job']}",
        f"Build: #{investigation['build']}",
        f"Status: {investigation['status']}",
        f"Root cause: {root_cause}",
        "",
        "Evidence:",
    ]
    for evidence_line in investigation.get("evidence", []):
        lines.append(f"- {evidence_line}")
    details = execution.get("details") or []
    if details:
        lines.append("")
        lines.append("Recommended next steps:")
        for detail in details:
            lines.append(f"- {detail}")
    return "\r\n".join(lines)


def _send_outlook_email(
    recipient: str,
    subject: str,
    body: str,
    mode: str,
) -> dict[str, str]:
    powershell = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not powershell:
        return {
            "email_status": "not_available",
            "message": "PowerShell was not found, so Outlook email could not be sent.",
        }

    normalized_mode = mode if mode in {"send", "draft"} else "send"
    script = """
param(
    [string]$recipient,
    [string]$subject,
    [string]$body,
    [string]$mode
)

$outlook = New-Object -ComObject Outlook.Application
$mail = $outlook.CreateItem(0)
$mail.To = $recipient
$mail.Subject = $subject
$mail.Body = $body

if ($mode -eq 'draft') {
    $mail.Save()
    Write-Output 'draft'
}
else {
    $mail.Send()
    Write-Output 'sent'
}
""".strip()

    script_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".ps1", delete=False) as handle:
            handle.write(script)
            script_path = handle.name

        result = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-File", script_path, recipient, subject, body, normalized_mode],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return {
            "email_status": "failed",
            "message": f"Failed to launch Outlook email command: {exc}",
        }
    finally:
        if script_path:
            try:
                Path(script_path).unlink(missing_ok=True)
            except OSError:
                pass

    if result.returncode != 0:
        error_text = (result.stderr or result.stdout or "Outlook email send failed").strip()
        return {
            "email_status": "failed",
            "message": f"Outlook email delivery failed: {error_text}",
        }

    outcome = (result.stdout or "").strip().lower() or normalized_mode
    if outcome == "draft":
        return {
            "email_status": "draft",
            "message": f"Saved an Outlook draft for {recipient}.",
        }
    return {
        "email_status": "sent",
        "message": f"Sent an Outlook email to {recipient}.",
    }


def _build_action_context(
    context: BootstrapContext,
    investigation: InvestigationRecord,
) -> dict[str, object]:
    job_name = investigation["job"]
    build_number = investigation["build"]
    job_details = extract_mcp_result(
        call_jenkins_mcp_with_context(
            context,
            _build_job_payload(job_name),
        )
    )
    last_successful_build = _extract_last_successful_build(job_details)
    commit_range = _collect_commit_range(context, job_name, last_successful_build, build_number)
    suspected_commits = _rank_suspected_commits(
        commit_range,
        str(investigation.get("failure_reason") or ""),
        investigation.get("root_cause_clues", []),
    )
    return {
        "last_successful_build": last_successful_build,
        "commit_range": commit_range,
        "suspected_commits": suspected_commits,
    }


def _build_job_payload(job_name: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "getJob",
            "arguments": {
                "jobFullName": job_name,
                "tree": "fullName,color,lastBuild[number,result,url],lastSuccessfulBuild[number,result,url]",
            },
        },
    }


def _build_details_payload(job_name: str, build_number: int) -> dict:
    arguments: dict[str, object] = {
        "jobFullName": job_name,
        "tree": "number,result,fullDisplayName,actions[causes[*]],url,changeSets[items[commitId,msg,timestamp,author[fullName],authorEmail]],changeSet[items[commitId,msg,timestamp,author[fullName],authorEmail]]",
    }
    if build_number > 0:
        arguments["buildNumber"] = build_number
    return {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "getBuild",
            "arguments": arguments,
        },
    }


def _extract_last_successful_build(result: dict | list | str | None) -> int | None:
    if not isinstance(result, dict):
        return None
    last_successful = result.get("lastSuccessfulBuild")
    if not isinstance(last_successful, dict):
        return None
    build_number = last_successful.get("number")
    try:
        return int(build_number)
    except (TypeError, ValueError):
        return None


def _collect_commit_range(
    context: BootstrapContext,
    job_name: str,
    last_successful_build: int | None,
    failed_build_number: int,
) -> list[CommitRecord]:
    if failed_build_number <= 0:
        return []

    first_candidate_build = failed_build_number
    if isinstance(last_successful_build, int) and 0 < last_successful_build < failed_build_number:
        first_candidate_build = last_successful_build + 1

    commits: list[CommitRecord] = []
    seen_commit_ids: set[str] = set()
    for build_number in range(first_candidate_build, failed_build_number + 1):
        build_details = extract_mcp_result(
            call_jenkins_mcp_with_context(
                context,
                _build_details_payload(job_name, build_number),
            )
        )
        for commit in _extract_commits(build_details, build_number):
            commit_id = commit["commit_id"]
            if commit_id in seen_commit_ids:
                continue
            seen_commit_ids.add(commit_id)
            commits.append(commit)
    return commits


def _extract_commits(
    result: dict | list | str | None,
    build_number: int,
) -> list[CommitRecord]:
    if not isinstance(result, dict):
        return []

    commit_containers: list[dict] = []
    for key in ("changeSets", "changeSet"):
        value = result.get(key)
        if isinstance(value, list):
            commit_containers.extend(item for item in value if isinstance(item, dict))
        elif isinstance(value, dict):
            commit_containers.append(value)

    commits: list[CommitRecord] = []
    for container in commit_containers:
        items = container.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            commit_id = str(item.get("commitId") or "").strip()
            if not commit_id:
                continue
            author = item.get("author") if isinstance(item.get("author"), dict) else {}
            commits.append(
                {
                    "commit_id": commit_id,
                    "message": str(item.get("msg") or "").strip(),
                    "author": str(author.get("fullName") or item.get("authorEmail") or "unknown").strip(),
                    "author_email": str(item.get("authorEmail") or "").strip(),
                    "timestamp": item.get("timestamp") if isinstance(item.get("timestamp"), int) else None,
                    "build": build_number,
                }
            )
    return commits


def _rank_suspected_commits(
    commits: list[CommitRecord],
    failure_reason: str,
    root_cause_clues: list[str],
) -> list[CommitRecord]:
    if not commits:
        return []

    failure_text = " ".join([failure_reason, *root_cause_clues]).lower()
    suspicion_keywords = _derive_suspicion_keywords(failure_text)
    scored_commits: list[tuple[int, int, CommitRecord]] = []
    for index, commit in enumerate(commits):
        message = commit["message"].lower()
        score = index
        score += sum(3 for keyword in suspicion_keywords if keyword in message)
        if any(keyword in message for keyword in ("jenkins", "pipeline", "credential", "token", "auth", "login", "agent", "label")):
            score += 2
        scored_commits.append((score, index, commit))

    scored_commits.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [commit for _, _, commit in scored_commits[:3]]


def _derive_suspicion_keywords(failure_text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9_\-]+", failure_text)
    stop_words = {
        "error",
        "failed",
        "failure",
        "stage",
        "build",
        "pipeline",
        "jenkins",
        "console",
        "output",
        "unable",
        "determine",
        "specific",
        "from",
        "the",
        "and",
        "for",
        "with",
    }
    return {token for token in tokens if len(token) >= 4 and token not in stop_words}


def _is_valid_developer_email(email: str) -> bool:
    normalized_email = email.strip().lower()
    if not normalized_email or "@" not in normalized_email:
        return False
    if "noreply" in normalized_email:
        return False
    return True