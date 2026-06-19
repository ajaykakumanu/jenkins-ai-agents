from __future__ import annotations

from typing import Any

from bootstrap import call_jenkins_mcp_with_context, extract_mcp_result
from models import BootstrapContext, BuildRecord


def run(context: BootstrapContext) -> list[BuildRecord]:
    response = call_jenkins_mcp_with_context(
        context,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "getJobs",
                "arguments": {
                    "skip": 0,
                    "limit": 10,
                    "tree": "jobs[name,fullName,url,color,lastBuild[number,result,url]],name,fullName,url,color,lastBuild[number,result,url]",
                },
            },
        },
    )
    result = extract_mcp_result(response)
    records = _extract_build_records(result)
    if records:
        return records
    return [{"job": "jenkins-mcp", "build": 0, "status": "UNKNOWN"}]


def _extract_build_records(result: dict | list | str | None) -> list[BuildRecord]:
    if isinstance(result, list):
        return _normalize_records(result)
    if isinstance(result, dict):
        if isinstance(result.get("result"), list):
            return _normalize_records(result["result"])
        for key in ("jobs", "builds", "items", "data"):
            value = result.get(key)
            if isinstance(value, list):
                return _normalize_records(value)
    return []


def _normalize_records(items: list[Any]) -> list[BuildRecord]:
    records: list[BuildRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        nested_jobs = item.get("jobs")
        if isinstance(nested_jobs, list):
            records.extend(_normalize_records(nested_jobs))
            continue
        job_name = str(item.get("job") or item.get("fullName") or item.get("name") or "unknown")
        last_build = item.get("lastBuild") if isinstance(item.get("lastBuild"), dict) else None
        build_value = item.get("build") or item.get("buildNumber") or (last_build or {}).get("number") or 0
        try:
            build_number = int(build_value)
        except (TypeError, ValueError):
            build_number = 0
        raw_status = item.get("status") or item.get("result") or (last_build or {}).get("result") or item.get("color") or "UNKNOWN"
        status = _normalize_status(str(raw_status))
        build_url = str((last_build or {}).get("url") or item.get("url") or "").strip()
        records.append(
            {
                "job": job_name,
                "build": build_number,
                "status": status,
                "build_number": build_number,
                "result": status,
                "url": build_url,
            }
        )
    return records


def _normalize_status(raw_status: str) -> str:
    normalized = raw_status.upper()
    color_map = {
        "BLUE": "SUCCESS",
        "RED": "FAILURE",
        "YELLOW": "UNSTABLE",
        "NOTBUILT": "NOTBUILT",
        "GREY": "ABORTED",
        "GRAY": "ABORTED",
        "DISABLED": "DISABLED",
    }
    if normalized.endswith("_ANIME"):
        normalized = normalized[:-6]
    return color_map.get(normalized, normalized)