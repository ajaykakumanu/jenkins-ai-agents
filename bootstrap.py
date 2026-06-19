from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib import error, request

from models import BootstrapContext


WORKSPACE_DIR = Path(__file__).resolve().parent
SETTINGS_CANDIDATES = [
    WORKSPACE_DIR / "settings.json",
    WORKSPACE_DIR / ".vscode" / "settings.json",
]
DEFAULT_MCP_PATH = "mcp-server/mcp"
SESSION_CACHE_PATH = WORKSPACE_DIR / ".jenkins_mcp_session.json"


def _debug(message: str) -> None:
    print(f"DEBUG: {message}", file=sys.stderr)


def _strip_jsonc_comments(text: str) -> str:
    result: list[str] = []
    in_string = False
    escaped = False
    index = 0

    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""

        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue

        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue

        if char == "/" and next_char == "/":
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue

        result.append(char)
        index += 1

    return "".join(result)


def _load_settings() -> dict:
    for settings_path in SETTINGS_CANDIDATES:
        if settings_path.exists():
            raw = settings_path.read_text(encoding="utf-8")
            return json.loads(_strip_jsonc_comments(raw))
    raise RuntimeError("Could not find settings.json in workspace root or .vscode directory")


def _resolve_profile_settings(settings: dict) -> tuple[dict, dict, str]:
    bootstrap_settings = settings.get("jenkins-mcp-bootstrap", {})
    profiles = bootstrap_settings.get("profiles")
    active_profile = (
        os.environ.get("JENKINS_BOOTSTRAP_PROFILE")
        or bootstrap_settings.get("activeProfile")
        or "DEV"
    )
    if isinstance(profiles, dict) and profiles:
        profile_settings = profiles.get(active_profile)
        if not isinstance(profile_settings, dict):
            available_profiles = ", ".join(sorted(profiles))
            raise RuntimeError(
                f"Unknown Jenkins bootstrap profile '{active_profile}'. Available profiles: {available_profiles}"
            )
        jenkins_settings = profile_settings.get("jenkins", {})
        return jenkins_settings, profile_settings, active_profile

    jenkins_settings = settings.get("jenkins-mcp-server.jenkins", {})
    return jenkins_settings, bootstrap_settings, active_profile


def _run_az_command(command: list[str], capture_output: bool) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=capture_output,
        text=True,
        check=False,
    )


def _ensure_azure_login(az_command: str) -> None:
    login_result = _run_az_command([az_command, "login", "--use-device-code"], capture_output=False)
    if login_result.returncode != 0:
        raise RuntimeError("az login failed")


def _build_keyvault_secret_command(az_command: str, vault_name: str, secret_name: str) -> list[str]:
    return [
        az_command,
        "keyvault",
        "secret",
        "show",
        "--vault-name",
        vault_name,
        "--name",
        secret_name,
        "--query",
        "value",
        "-o",
        "tsv",
    ]


def _is_azure_interaction_error(error_text: str) -> bool:
    return any(token in error_text for token in ["AADSTS70043", "token_expired", "InteractionRequired"])


def _build_mcp_endpoint(env: dict[str, str]) -> str:
    return f"{env['JENKINS_URL']}/{env['JENKINS_MCP_PATH'].lstrip('/')}"


def _build_basic_auth_header(username: str, token: str) -> str:
    raw_token = f"{username}:{token}".encode("utf-8")
    return "Basic " + base64.b64encode(raw_token).decode("ascii")


def _load_cached_session() -> dict[str, str] | None:
    if not SESSION_CACHE_PATH.exists():
        return None

    try:
        cached_session = json.loads(SESSION_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    session_id = cached_session.get("session_id")
    endpoint = cached_session.get("endpoint")
    if not session_id or not endpoint:
        return None

    return {"session_id": session_id, "endpoint": endpoint}


def _save_cached_session(session_id: str, endpoint: str) -> None:
    SESSION_CACHE_PATH.write_text(
        json.dumps({"session_id": session_id, "endpoint": endpoint}, indent=2),
        encoding="utf-8",
    )


def _ensure_cached_session(session_id: str, endpoint: str) -> None:
    cached_session = _load_cached_session()
    if cached_session == {"session_id": session_id, "endpoint": endpoint}:
        return
    _save_cached_session(session_id, endpoint)


def _clear_cached_session() -> None:
    try:
        SESSION_CACHE_PATH.unlink(missing_ok=True)
    except OSError:
        _debug("Failed to delete cached MCP session file")


def _read_secret_with_az(vault_name: str, secret_name: str, subscription_id: str | None) -> str:
    az_command = shutil.which("az") or shutil.which("az.cmd")
    if not az_command:
        raise RuntimeError("Azure CLI was not found in PATH")

    account_show_result = _run_az_command([az_command, "account", "show", "--output", "json"], capture_output=True)
    if account_show_result.returncode != 0:
        _ensure_azure_login(az_command)

    if subscription_id:
        account_result = _run_az_command(
            [az_command, "account", "set", "--subscription", subscription_id],
            capture_output=True,
        )
        if account_result.returncode != 0:
            error_text = account_result.stderr.strip() or account_result.stdout.strip() or "az account set failed"
            raise RuntimeError(error_text)

    secret_command = _build_keyvault_secret_command(az_command, vault_name, secret_name)
    secret_result = _run_az_command(secret_command, capture_output=True)
    if secret_result.returncode != 0:
        error_text = secret_result.stderr.strip() or secret_result.stdout.strip() or "az keyvault secret show failed"
        if _is_azure_interaction_error(error_text):
            _ensure_azure_login(az_command)
            secret_result = _run_az_command(secret_command, capture_output=True)
            if secret_result.returncode != 0:
                error_text = secret_result.stderr.strip() or secret_result.stdout.strip() or "az keyvault secret show failed"
        raise RuntimeError(error_text)

    secret_value = secret_result.stdout.strip()
    if not secret_value:
        raise RuntimeError(f"Secret '{secret_name}' in vault '{vault_name}' returned an empty value")
    return secret_value


def load_environment() -> dict[str, str]:
    settings = _load_settings()
    jenkins_settings, bootstrap_settings, active_profile = _resolve_profile_settings(settings)
    runtime_environment = (
        os.environ.get("JENKINS_BOOTSTRAP_ENV")
        or bootstrap_settings.get("environment")
        or "development"
    )
    is_production = runtime_environment.strip().lower() == "production"

    jenkins_url = os.environ.get("JENKINS_URL") or jenkins_settings.get("url")
    jenkins_user = (
        os.environ.get("JENKINS_USER")
        or os.environ.get("JENKINS_USERNAME")
        or jenkins_settings.get("username")
    )
    configured_token = jenkins_settings.get("token")
    inline_token = (
        os.environ.get("JENKINS_API_TOKEN")
        or os.environ.get("JENKINS_TOKEN")
    )
    if not inline_token and not is_production:
        inline_token = configured_token
    key_vault_name = os.environ.get("JENKINS_KEYVAULT_NAME") or bootstrap_settings.get("keyVaultName")
    token_secret_name = os.environ.get("JENKINS_TOKEN_SECRET_NAME") or bootstrap_settings.get("tokenSecretName")
    subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID") or bootstrap_settings.get("subscriptionId")
    subscription_name = os.environ.get("AZURE_SUBSCRIPTION_NAME") or bootstrap_settings.get("subscriptionName")
    mcp_path = os.environ.get("JENKINS_MCP_PATH") or DEFAULT_MCP_PATH

    missing = []
    if not jenkins_url:
        missing.append("jenkins-mcp-server.jenkins.url")
    if not jenkins_user:
        missing.append("jenkins-mcp-server.jenkins.username")
    if not inline_token and not key_vault_name:
        missing.append("jenkins-mcp-bootstrap.keyVaultName")
    if not inline_token and not token_secret_name:
        missing.append("jenkins-mcp-bootstrap.tokenSecretName")
    if missing:
        raise RuntimeError("Missing required configuration: " + ", ".join(missing))

    jenkins_token = inline_token or _read_secret_with_az(key_vault_name, token_secret_name, subscription_id)
    env = {
        "JENKINS_URL": jenkins_url.rstrip("/"),
        "JENKINS_USER": jenkins_user,
        "JENKINS_USERNAME": jenkins_user,
        "JENKINS_API_TOKEN": jenkins_token,
        "JENKINS_TOKEN": jenkins_token,
        "JENKINS_KEYVAULT_NAME": key_vault_name or "",
        "JENKINS_TOKEN_SECRET_NAME": token_secret_name or "",
        "JENKINS_MCP_PATH": mcp_path,
        "AZURE_SUBSCRIPTION_NAME": subscription_name or "",
        "JENKINS_BOOTSTRAP_ENV": runtime_environment,
        "JENKINS_BOOTSTRAP_PROFILE": active_profile,
    }
    if subscription_id:
        env["AZURE_SUBSCRIPTION_ID"] = subscription_id

    os.environ.update(env)
    return env


def _post_mcp_request(
    endpoint: str,
    auth_header: str,
    payload: dict,
    session_id: str | None = None,
) -> tuple[str, str | None]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Authorization": auth_header,
    }
    if session_id:
        headers["mcp-session-id"] = session_id

    request_body = json.dumps(payload).encode("utf-8")
    http_request = request.Request(
        endpoint,
        data=request_body,
        method="POST",
        headers=headers,
    )

    with request.urlopen(http_request, timeout=30) as response:
        response_body = response.read().decode("utf-8")
        response_session_id = response.headers.get("mcp-session-id") or session_id
        return response_body, response_session_id


def _initialize_mcp_session(endpoint: str, auth_header: str) -> str:
    initialize_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {
                "name": "python-jenkins-mcp-client",
                "version": "0.1.0",
            },
        },
    }
    _, session_id = _post_mcp_request(endpoint, auth_header, initialize_payload)
    if not session_id:
        raise RuntimeError("Jenkins MCP server did not return an mcp-session-id")
    _save_cached_session(session_id, endpoint)
    return session_id


def call_jenkins_mcp(env: dict[str, str], json_body: dict | None = None) -> dict | list | str | None:
    username = env["JENKINS_USER"]
    token = env["JENKINS_API_TOKEN"]
    endpoint = _build_mcp_endpoint(env)
    auth_header = _build_basic_auth_header(username, token)
    payload = json_body or {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {
                "name": "python-jenkins-mcp-client",
                "version": "0.1.0",
            },
        },
    }
    method_name = payload.get("method")

    cached_session = _load_cached_session()
    session_id = None
    if cached_session and cached_session.get("endpoint") == endpoint:
        session_id = cached_session["session_id"]

    if method_name == "initialize":
        _clear_cached_session()

    try:
        if method_name == "initialize":
            response_body, session_id = _post_mcp_request(endpoint, auth_header, payload)
            if session_id:
                _save_cached_session(session_id, endpoint)
        else:
            if not session_id:
                session_id = _initialize_mcp_session(endpoint, auth_header)
            response_body, session_id = _post_mcp_request(endpoint, auth_header, payload, session_id=session_id)
    except error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        if exc.code == 400 and "Session ID required in mcp-session-id header" in details:
            _clear_cached_session()
            session_id = _initialize_mcp_session(endpoint, auth_header)
            response_body, session_id = _post_mcp_request(endpoint, auth_header, payload, session_id=session_id)
        else:
            raise RuntimeError(f"HTTP {exc.code} calling {endpoint}: {details}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"Connection failed for {endpoint}: {exc.reason}") from exc

    if not response_body.strip():
        return None

    return _parse_mcp_response_body(response_body)


def connect_jenkins_mcp(env: dict[str, str]) -> dict[str, str]:
    endpoint = _build_mcp_endpoint(env)
    cached_session = _load_cached_session()
    if cached_session and cached_session.get("endpoint") == endpoint:
        return {
            "mcp_endpoint": endpoint,
            "mcp_session_id": cached_session["session_id"],
        }

    username = env["JENKINS_USER"]
    token = env["JENKINS_API_TOKEN"]
    auth_header = _build_basic_auth_header(username, token)
    session_id = _initialize_mcp_session(endpoint, auth_header)
    return {
        "mcp_endpoint": endpoint,
        "mcp_session_id": session_id,
    }


def environment_from_context(context: BootstrapContext) -> dict[str, str]:
    mcp_path = str(context.metadata.get("mcp_path") or DEFAULT_MCP_PATH)
    env = {
        "JENKINS_URL": context.jenkins_url.rstrip("/"),
        "JENKINS_USER": context.jenkins_username,
        "JENKINS_USERNAME": context.jenkins_username,
        "JENKINS_API_TOKEN": context.jenkins_api_token,
        "JENKINS_TOKEN": context.jenkins_api_token,
        "JENKINS_MCP_PATH": mcp_path,
    }
    if context.key_vault_name:
        env["JENKINS_KEYVAULT_NAME"] = context.key_vault_name
    if context.secret_name:
        env["JENKINS_TOKEN_SECRET_NAME"] = context.secret_name
    if context.subscription_id:
        env["AZURE_SUBSCRIPTION_ID"] = context.subscription_id
    subscription_name = context.metadata.get("subscription_name")
    if isinstance(subscription_name, str) and subscription_name:
        env["AZURE_SUBSCRIPTION_NAME"] = subscription_name
    return env


def call_jenkins_mcp_with_context(
    context: BootstrapContext,
    json_body: dict | None = None,
) -> dict | list | str | None:
    env = environment_from_context(context)
    _ensure_cached_session(context.mcp_session_id, context.mcp_endpoint)
    return call_jenkins_mcp(env, json_body=json_body)


def extract_mcp_result(response: dict | list | str | None) -> dict | list | str | None:
    parsed_response = _unwrap_content_text(response)
    if not isinstance(parsed_response, dict):
        return parsed_response
    if "result" in parsed_response:
        return parsed_response["result"]
    return parsed_response


def _parse_mcp_response_body(response_body: str) -> dict | list | str:
    try:
        return json.loads(response_body)
    except ValueError:
        pass

    event_data_lines = [
        line[len("data:") :].strip()
        for line in response_body.splitlines()
        if line.startswith("data:")
    ]
    if not event_data_lines:
        return response_body

    event_data = "\n".join(event_data_lines)
    try:
        return json.loads(event_data)
    except ValueError:
        return event_data


def _unwrap_content_text(response: dict | list | str | None) -> dict | list | str | None:
    if not isinstance(response, dict):
        return response

    result = response.get("result")
    if not isinstance(result, dict):
        return response

    content = result.get("content")
    if not isinstance(content, list):
        return response

    text_blocks = [
        item.get("text")
        for item in content
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    if not text_blocks:
        return response

    combined_text = "\n".join(text_blocks).strip()
    try:
        return json.loads(combined_text)
    except ValueError:
        return combined_text


def azure_login() -> dict[str, str]:
    env = load_environment()
    return {
        "subscription_id": env.get("AZURE_SUBSCRIPTION_ID", ""),
        "tenant_id": os.getenv("AZURE_TENANT_ID", ""),
        "authenticated": "true",
    }


def read_key_vault_secret() -> dict[str, str]:
    env = load_environment()
    return {
        "jenkins_url": env["JENKINS_URL"],
        "jenkins_username": env["JENKINS_USERNAME"],
        "jenkins_api_token": env["JENKINS_API_TOKEN"],
        "key_vault_name": env.get("JENKINS_KEYVAULT_NAME", ""),
        "secret_name": env.get("JENKINS_TOKEN_SECRET_NAME", "jenkins-api-token"),
        "vault_uri": os.getenv("KEY_VAULT_URI", ""),
        "subscription_name": env.get("AZURE_SUBSCRIPTION_NAME", ""),
    }


def bootstrap() -> BootstrapContext:
    env = load_environment()
    azure_session = azure_login()
    jenkins_secret = read_key_vault_secret()
    mcp_session = connect_jenkins_mcp(env)
    return BootstrapContext(
        jenkins_url=jenkins_secret["jenkins_url"],
        jenkins_username=jenkins_secret["jenkins_username"],
        jenkins_api_token=jenkins_secret["jenkins_api_token"],
        mcp_endpoint=mcp_session["mcp_endpoint"],
        mcp_session_id=mcp_session["mcp_session_id"],
        subscription_id=azure_session["subscription_id"] or None,
        key_vault_name=jenkins_secret["key_vault_name"] or None,
        secret_name=jenkins_secret["secret_name"] or None,
        vault_uri=jenkins_secret["vault_uri"] or None,
        metadata={
            "tenant_id": azure_session["tenant_id"] or None,
            "subscription_name": jenkins_secret["subscription_name"] or None,
            "mcp_path": env["JENKINS_MCP_PATH"],
            "session_cache_path": str(SESSION_CACHE_PATH),
        },
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Bootstrap Jenkins MCP access and initialize a reusable session.")
    parser.add_argument(
        "--payload",
        help="Optional JSON payload to POST to the Jenkins MCP endpoint. Defaults to an initialize request.",
    )
    args = parser.parse_args()

    try:
        env = load_environment()
        payload = json.loads(args.payload) if args.payload else None
        result = call_jenkins_mcp(env, json_body=payload)
    except (RuntimeError, json.JSONDecodeError) as runtime_error:
        print(f"Request failed: {runtime_error}", file=sys.stderr)
        return 1

    if result is not None:
        if isinstance(result, (dict, list)):
            print(json.dumps(result, indent=2))
        else:
            print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())