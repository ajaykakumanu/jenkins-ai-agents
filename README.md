# Jenkins Multi-Agent Orchestrator

This repository implements a small Jenkins investigation workflow in Python. It uses one shared bootstrap step and three focused agents.

## Overview

The flow is sequential:

1. `bootstrap.py` loads configuration, resolves credentials, and opens or reuses a Jenkins MCP session.
2. `agent_1_build_status_collector.py` retrieves current Jenkins jobs and their latest build state.
3. `agent_2_failure_investigator.py` analyzes failed or unstable builds and extracts failure evidence.
4. `agent_3_action_recommender.py` maps the failure to an action, can retrigger jobs, compare with previous successful runs, inspect commit history, and send Outlook notifications.

The top-level entrypoint is `orchestrator.py`.

## AI/LLM and Token Cost Transparency

Short answer: yes, this is an agent-style workflow, but the Python code in this repository does not directly call a hosted LLM API.

- Agent behavior: the three agents perform sequential automation steps (collect, investigate, recommend) with rule-based and heuristic logic.
- LLM model configured in this repo: none.
- Direct token billing from this Python code: none.

Why you still might see AI/token cost outside this repo:

- If your Jenkins MCP server is backed by an AI provider, that external service may use tokens.
- If your Jenkins jobs call LLM services (for example through build steps, plugins, or scripts), those calls are billed by that provider.
- Azure Key Vault and Azure CLI operations have their own platform costs, but they are not token-based LLM charges.

Current cost matrix for this repository code:

| Area | Used here | Model | Token cost from this repo |
| --- | --- | --- | --- |
| Python agents (`agent_1`, `agent_2`, `agent_3`) | Yes | N/A | 0 |
| Local fallback labeled `llm_fallback` in Agent 2 | Yes (heuristic label only) | None | 0 |
| Direct OpenAI/Azure OpenAI/Anthropic API call | No | None | 0 |
| Jenkins MCP endpoint | Yes | Depends on your Jenkins MCP backend | Not billed by this repo directly |

How to document actual model and token price in your deployment:

1. Check your Jenkins MCP server configuration to see whether it routes to an LLM provider.
2. Record provider, model name, and per-1M token rates in this README for your environment.
3. Add run-time telemetry in Jenkins or MCP logs for prompt/completion token counts if needed.

## Requirements

- Python 3.10 or later
- Azure CLI available on `PATH`
- Network access to the configured Jenkins instance
- Jenkins credentials
- Access to Azure Key Vault when using profiles that do not store the Jenkins token inline
- Outlook installed on Windows if you want Agent 3 to send email notifications

The code uses only Python standard library modules.

## Configuration

Runtime settings are loaded from `settings.json` in the workspace root or `.vscode/settings.json`.

Required Jenkins settings:

- `jenkins-mcp-bootstrap.profiles.<PROFILE>.jenkins.url`
- `jenkins-mcp-bootstrap.profiles.<PROFILE>.jenkins.username`
- Either `jenkins-mcp-bootstrap.profiles.<PROFILE>.jenkins.token` or Key Vault settings for secret resolution

Required Key Vault settings when the token is not inline:

- `jenkins-mcp-bootstrap.profiles.<PROFILE>.keyVaultName`
- `jenkins-mcp-bootstrap.profiles.<PROFILE>.tokenSecretName`
- `jenkins-mcp-bootstrap.profiles.<PROFILE>.subscriptionId`

Optional environment overrides:

- `JENKINS_BOOTSTRAP_PROFILE`
- `JENKINS_BOOTSTRAP_ENV`
- `JENKINS_URL`
- `JENKINS_USER` or `JENKINS_USERNAME`
- `JENKINS_API_TOKEN` or `JENKINS_TOKEN`
- `JENKINS_KEYVAULT_NAME`
- `JENKINS_TOKEN_SECRET_NAME`
- `AZURE_SUBSCRIPTION_ID`
- `JENKINS_MCP_PATH`
- `JENKINS_OUTLOOK_MODE`
- `JENKINS_NOTIFICATION_RECIPIENT`

`JENKINS_OUTLOOK_MODE` supports:

- `send`: send Outlook mail immediately
- `draft`: save an Outlook draft instead of sending

## How To Run

Open a terminal in the repository root:

```powershell
cd C:\jenkins-ai-agents
```

Activate the virtual environment on Windows:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.\.venv\Scripts\Activate.ps1
```

If you do not want to activate the environment, use the interpreter directly in the commands below:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe
```

Run bootstrap only to verify configuration, credential resolution, and Jenkins MCP session setup:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe bootstrap.py
```

Collect current Jenkins jobs:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe -c "import json; from bootstrap import bootstrap; from agent_1_build_status_collector import run; print(json.dumps(run(bootstrap()), indent=2))"
```

Investigate failed jobs with Agent 1 and Agent 2:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe -c "import json; from bootstrap import bootstrap; from agent_1_build_status_collector import run as collect; from agent_2_failure_investigator import run as investigate; ctx=bootstrap(); print(json.dumps(investigate(ctx, collect(ctx)), indent=2))"
```

Run the full sequential flow with all three agents:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe orchestrator.py
```

Run the latest-build investigation for a single Jenkins job such as `sample-job`:

```powershell
C:/jenkins-ai-agents/.venv/Scripts/python.exe -c "import json; from bootstrap import bootstrap, call_jenkins_mcp_with_context, extract_mcp_result; from agent_2_failure_investigator import troubleshoot; from agent_3_action_recommender import run as recommend; ctx=bootstrap(); job=extract_mcp_result(call_jenkins_mcp_with_context(ctx, {'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'getJob','arguments':{'jobFullName':'sample-job','tree':'fullName,color,lastBuild[number,result,url],lastSuccessfulBuild[number,result,url]'}}})); last_build=job['lastBuild']; build_number=int(last_build['number']); status=str(last_build['result']); build={'job':'sample-job','build':build_number,'status':status,'build_number':build_number,'result':status,'url':last_build['url']}; inv=troubleshoot(ctx, build); rec=recommend(ctx, [build], [inv]); print(json.dumps({'build': build, 'investigation': inv, 'recommendation': rec}, indent=2))"
```

Expected top-level orchestrator output:

```json
{
  "context": { ... },
  "builds": [ ... ],
  "investigations": [ ... ],
  "recommendation": { ... }
}
```

## Agent Responsibilities

### Agent 1: Build Status Collector

- Calls Jenkins `getJobs`
- Normalizes job, build number, status, and URL
- Returns structured build metadata

Example output:

```json
{
  "job": "sample-job",
  "build": 8,
  "status": "FAILURE",
  "build_number": 8,
  "result": "FAILURE",
  "url": "https://jenkins.example.com/job/sample-job/8/"
}
```

### Agent 2: Failure Investigator

- Reads build details and console logs
- Matches known failures from `errors_list.json`
- Falls back to heuristic analysis when no rule matches
- Returns error categories, evidence, and root-cause clues

Example output:

```json
{
  "job": "sample-job",
  "build": 8,
  "status": "FAILURE",
  "failure_reason": "org.codehaus.groovy.control.MultipleCompilationErrorsException: startup failed:",
  "detected_errors": ["llm_compile_failure"],
  "evidence": [
    "WorkflowScript: 8: unexpected token: } @ line 8, column 13."
  ]
}
```

### Agent 3: Action Recommender

- Resolves actions from `errors_list.json`
- Supports retry, credential checks, workspace cleanup, build comparison, and commit-based root-cause review
- Sends Outlook notifications for actions that require human follow-up
- Falls back to the default recipient when a real developer email is not available

Example output:

```json
{
  "action": "check_credentials",
  "reason": "Non-retryable authentication failure detected.",
  "next_step": "Verify Jenkins or upstream system credentials, tokens, and permissions before retrying."
}
```

## Flow

```mermaid
flowchart LR
    A[settings.json] --> B[bootstrap.py]
    B --> C[BootstrapContext]
    C --> D[Agent 1<br/>Build Status Collector]
    D --> E[Agent 2<br/>Failure Investigator]
    E --> F[Agent 3<br/>Action Recommender]
    F --> G[JSON Output / Notification]
```

## Session Reuse

The Jenkins MCP session is shared in two ways:

- in memory through `BootstrapContext`
- on disk through `.jenkins_mcp_session.json`

This keeps later agent calls on the same Jenkins MCP session instead of reconnecting for every step.

## Files

- `settings.json`: environment profiles and Jenkins/bootstrap configuration
- `bootstrap.py`: configuration loading, credential resolution, Azure Key Vault lookup, and Jenkins MCP session setup
- `models.py`: shared dataclasses and typed records
- `agent_1_build_status_collector.py`: Jenkins job and build status collection
- `agent_2_failure_investigator.py`: build log and error analysis
- `agent_3_action_recommender.py`: action selection, Jenkins follow-up actions, commit inspection, and Outlook notifications
- `errors_list.json`: rule-to-action mapping for known failure categories
- `orchestrator.py`: sequential coordinator for the full workflow

## Notes

- Some Jenkins jobs may load their `Jenkinsfile` from a remote repository rather than the sample file in `testfiles/Jenkinsfile`.
- Jenkins change sets sometimes expose `noreply` addresses. When possible, Agent 3 uses commit author email from repository history for developer notifications.
- Keep real hostnames, usernames, tokens, subscription IDs, and internal email addresses out of committed files. Use placeholders in `settings.json` and environment variables for local secrets.

## Output Shape

The orchestrator returns a JSON document with:

- `context`: bootstrap/session context
- `builds`: Agent 1 output
- `investigations`: Agent 2 output
- `recommendation`: Agent 3 output

This output shape matters because each stage builds on the previous one:

- `context` is the shared session contract
- `builds` is the broad inventory
- `investigations` is the narrowed failure analysis
- `recommendation` is the operator-facing action summary

## Recommended Next Improvements

1. Align Agent 1, Agent 2, and Agent 3 code with the validated Jenkins MCP tool names.
2. Add pagination support in Agent 1 so multiple job pages can be collected.
3. Improve Agent 2 to extract structured error summaries from stack traces.
4. Add tests for profile switching and MCP response normalization.

## FAQ

### Why is there a field named `llm_fallback` in Agent 2?

It is a label for heuristic fallback analysis in code, not a hosted LLM API call.

### How do I set notification recipient without changing code?

Set `JENKINS_NOTIFICATION_RECIPIENT` in your environment. If not set, Agent 3 uses the default fallback recipient from configuration code.