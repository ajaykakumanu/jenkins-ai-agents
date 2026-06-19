from __future__ import annotations

import json
import re
from pathlib import Path

from bootstrap import call_jenkins_mcp_with_context, extract_mcp_result
from models import ActionRuleRecord, BootstrapContext, BuildRecord, CommitRecord, InvestigationRecord


WORKSPACE_DIR = Path(__file__).resolve().parent
ERRORS_LIST_PATH = WORKSPACE_DIR / "errors_list.json"


def run(context: BootstrapContext, builds: list[BuildRecord]) -> list[InvestigationRecord]:
    failing_states = {"FAILURE", "UNSTABLE", "ABORTED"}
    investigations: list[InvestigationRecord] = []
    for build in builds:
        if build["status"] not in failing_states:
            continue
        investigations.append(troubleshoot(context, build))
    return investigations


def troubleshoot(context: BootstrapContext, build: BuildRecord) -> InvestigationRecord:
    job_name = build["job"]
    build_number = build["build"]
    build_details = extract_mcp_result(
        call_jenkins_mcp_with_context(
            context,
            _build_details_payload(job_name, build_number),
        )
    )
    log_details = extract_mcp_result(
        call_jenkins_mcp_with_context(
            context,
            _build_log_payload(job_name, build_number),
        )
    )

    root_cause_clues = _extract_root_cause_clues(build_details, log_details)
    failure_reason = _extract_failure_reason(log_details, root_cause_clues)
    analysis = _analyze_failure(log_details, root_cause_clues, failure_reason)

    return {
        "job": job_name,
        "build": build_number,
        "status": build["status"],
        "root_cause_clues": root_cause_clues,
        "failure_reason": failure_reason,
        "detected_errors": analysis["detected_errors"],
        "evidence": analysis["evidence"],
        "analysis_source": analysis["analysis_source"],
        "analysis_summary": analysis["analysis_summary"],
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


def _build_log_payload(job_name: str, build_number: int) -> dict:
    arguments: dict[str, object] = {
        "jobFullName": job_name,
        "skip": -120,
        "limit": 120,
    }
    if build_number > 0:
        arguments["buildNumber"] = build_number
    return {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "getBuildLog",
            "arguments": arguments,
        },
    }


def _extract_root_cause_clues(
    build_details: dict | list | str | None,
    log_details: dict | list | str | None,
) -> list[str]:
    log_lines = _extract_log_lines(log_details)
    interesting_lines = _extract_interesting_log_lines(log_lines)
    if interesting_lines:
        return interesting_lines[:5]

    cause_lines = _extract_cause_lines(build_details)
    if cause_lines:
        return cause_lines

    if log_lines:
        return log_lines[-5:]

    return [
        "Review Jenkins console log for stack traces or failed shell steps.",
        "Confirm whether the last deployment changed secrets, agents, or tool versions.",
    ]


def _extract_failure_reason(
    log_details: dict | list | str | None,
    root_cause_clues: list[str],
) -> str:
    log_lines = _extract_log_lines(log_details)
    for line in reversed(log_lines):
        if any(token in line for token in ("ERROR:", "Exception", "Caused by:")):
            return line.strip()
    for line in reversed(log_lines):
        if "FAILURE" in line and line.strip() != "Finished: FAILURE":
            return line.strip()
    if root_cause_clues:
        return root_cause_clues[0]
    return "Unable to determine a specific failure reason from the Jenkins console output."


def _extract_interesting_log_lines(log_lines: list[str]) -> list[str]:
    matches: list[str] = []
    for index, line in enumerate(log_lines):
        if not any(token in line for token in ("Exception", "ERROR", "Error", "FAILURE", "Caused by:")):
            continue
        start = max(index - 1, 0)
        end = min(index + 2, len(log_lines))
        for snippet_line in log_lines[start:end]:
            if snippet_line not in matches:
                matches.append(snippet_line)
    return matches


def _analyze_failure(
    log_details: dict | list | str | None,
    root_cause_clues: list[str],
    failure_reason: str,
) -> dict[str, object]:
    log_lines = _extract_log_lines(log_details)
    searchable_lines = [*root_cause_clues, failure_reason, *log_lines]
    matched_rules = _match_rules(searchable_lines, _load_error_rules())
    if matched_rules:
        detected_errors: list[str] = []
        evidence: list[str] = []
        for rule, matched_line in matched_rules:
            error_name = str(rule.get("error") or "unknown_failure")
            if error_name not in detected_errors:
                detected_errors.append(error_name)
            if matched_line not in evidence:
                evidence.append(matched_line)

        primary_rule = matched_rules[0][0]
        return {
            "detected_errors": detected_errors,
            "evidence": evidence[:5],
            "analysis_source": "rules",
            "analysis_summary": f"Matched JSON rule '{primary_rule.get('error', 'unknown_failure')}' from console log evidence.",
        }

    return _fallback_llm_analysis(searchable_lines, failure_reason)


def _load_error_rules() -> list[ActionRuleRecord]:
    raw = json.loads(ERRORS_LIST_PATH.read_text(encoding="utf-8"))
    rules = raw.get("rules") if isinstance(raw, dict) else None
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict) and isinstance(rule.get("error"), str)]


def _match_rules(
    searchable_lines: list[str],
    action_rules: list[ActionRuleRecord],
) -> list[tuple[ActionRuleRecord, str]]:
    matches: list[tuple[ActionRuleRecord, str]] = []
    for rule in action_rules:
        patterns = rule.get("match_patterns")
        if not isinstance(patterns, list) or not patterns:
            continue
        matched_line = _find_matching_line(searchable_lines, tuple(str(pattern) for pattern in patterns))
        if matched_line:
            matches.append((rule, matched_line))
    return matches


def _fallback_llm_analysis(
    searchable_lines: list[str],
    failure_reason: str,
) -> dict[str, object]:
    failure_text = " ".join(searchable_lines).lower()
    evidence = [line for line in searchable_lines if line][:3]

    if any(token in failure_text for token in ("compile", "compilation", "javac", "tsc", "assertionerror", "test failure")):
        return {
            "detected_errors": ["llm_compile_failure"],
            "evidence": evidence or [failure_reason],
            "analysis_source": "llm_fallback",
            "analysis_summary": "No JSON rule matched. Fallback analysis suggests a compile or test regression introduced by recent code changes.",
        }

    return {
        "detected_errors": ["llm_unknown_failure"],
        "evidence": evidence or [failure_reason],
        "analysis_source": "llm_fallback",
        "analysis_summary": "No JSON rule matched. Fallback analysis could not isolate a deterministic failure class, so escalation is recommended.",
    }


def _find_matching_line(lines: list[str], patterns: tuple[str, ...]) -> str | None:
    for line in lines:
        normalized_line = line.lower()
        if "timeout" in patterns and "# timeout=" in normalized_line:
            continue
        if any(pattern in normalized_line for pattern in patterns):
            return line.strip()
    return None


def _extract_log_lines(result: dict | list | str | None) -> list[str]:
    if isinstance(result, str):
        return [line.strip() for line in result.splitlines() if line.strip()]
    if isinstance(result, dict):
        lines = result.get("lines")
        if isinstance(lines, list):
            return [str(line).strip() for line in lines if str(line).strip()]
        for key in ("logs", "log", "console", "message", "content"):
            value = result.get(key)
            if isinstance(value, str):
                return _extract_log_lines(value)
            if isinstance(value, list):
                return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(result, list):
        return [str(item).strip() for item in result if str(item).strip()]
    return []


def _extract_cause_lines(result: dict | list | str | None) -> list[str]:
    if not isinstance(result, dict):
        return []
    actions = result.get("actions")
    if not isinstance(actions, list):
        return []
    causes: list[str] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_causes = action.get("causes")
        if not isinstance(action_causes, list):
            continue
        for cause in action_causes:
            if not isinstance(cause, dict):
                continue
            short_description = cause.get("shortDescription")
            if isinstance(short_description, str) and short_description.strip():
                causes.append(short_description.strip())
    return causes[:3]