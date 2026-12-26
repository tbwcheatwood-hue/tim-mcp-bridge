"""Client integration profiles and configuration checks for Tim's MCP Bridge.

Profiles describe how independent MCP clients reach the bridge. They never
claim that a model-serving endpoint is an MCP client. Every profile carries an
honest verification level:

* ``verified`` — confirmed by local code/tests or a real handshake.
* ``conditional`` — supported only when a version/setting or operator step is met.
* ``unverified`` — not confirmed on this machine; use only after checking.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_LAUNCHER = "~/.local/bin/tim-mcp-bridge"
DEFAULT_WORKSPACE = "."
SECRET_KEY_MARKERS = (
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "private_key",
)


def _standard_setup(launcher: str = DEFAULT_LAUNCHER) -> dict[str, Any]:
    return {
        "command": launcher,
        "args": [],
        "env": {
            "BRIDGE_READ_ONLY": "true",
            "BRIDGE_WRITE_ALLOW": "mcp-integration-test",
        },
    }


def _profiles(launcher: str) -> dict[str, dict[str, Any]]:
    setup = _standard_setup(launcher)
    return {
        "source-forge": {
            "name": "Source Forge",
            "client_type": "desktop MCP host and coding agent",
            "transport": "stdio",
            "verification": "verified",
            "evidence": "source-forge/src/main/services/mcp.ts spawns the bridge launcher over stdio "
            "and speaks newline-delimited JSON-RPC with the tool list from tools/list.",
            "config_format": "application settings (Bridge command and env); no separate mcpServers file required",
            "config_paths": [],
            "setup": copy.deepcopy(setup),
            "setup_snippet": {
                "mcpServers": {"tim-bridge": copy.deepcopy(setup)}
            },
            "notes": [
                "Source Forge sets BRIDGE_WORKSPACE to the selected workspace and BRIDGE_WRITE_ALLOW to '' when the operator enables writes.",
                "Read-only is the Source Forge default; writes stay off until the operator enables them.",
                "Source Forge supports MCP elicitation for operator confirmation.",
            ],
            "limitations": [
                "Model inference is supplied by LM Studio; Source Forge is the MCP client and agent host.",
            ],
        },
        "freebuff": {
            "name": "Freebuff Desktop and CLI",
            "client_type": "MCP host and coding agent",
            "transport": "stdio",
            "verification": "verified",
            "evidence": "The bridge README documents Freebuff reading ~/.agents/mcp.json (project .agents/mcp.json overrides), "
            "with Desktop approvals stored separately in ~/.freebuff/mcp.json.",
            "config_format": "mcpServers JSON",
            "config_paths": ["~/.agents/mcp.json", ".agents/mcp.json"],
            "setup": copy.deepcopy(setup),
            "setup_snippet": {
                "mcpServers": {"tim-bridge": copy.deepcopy(setup)}
            },
            "notes": [
                "Desktop keeps its own approval state in ~/.freebuff/mcp.json; that file appears only after the operator approves the server once in the UI.",
                "CLI and Desktop share ~/.agents/mcp.json, but the Desktop approval file is Desktop-only.",
                "The wizard never writes ~/.freebuff/mcp.json.",
            ],
            "limitations": [
                "A missing ~/.freebuff/mcp.json means 'not approved yet', not a broken config.",
            ],
        },
        "generic-stdio": {
            "name": "Generic stdio MCP client",
            "client_type": "MCP host",
            "transport": "stdio",
            "verification": "verified",
            "evidence": "scripts/mcp_probe.py and the wizard perform a real JSON-RPC initialize, tools/list and tools/call handshake over stdio.",
            "config_format": "mcpServers JSON",
            "config_paths": [],
            "setup": copy.deepcopy(setup),
            "setup_snippet": {
                "mcpServers": {"tim-bridge": copy.deepcopy(setup)}
            },
            "notes": [
                "Point the client at the installed launcher, not at a copy of the Python entry point.",
                "Keep policy in the launcher or client-server environment, not in model prompts.",
            ],
            "limitations": [
                "The client must support newline-delimited JSON-RPC over stdio.",
            ],
        },
        "lm-studio": {
            "name": "LM Studio",
            "client_type": "MCP host (LM Studio app >= 0.3.17) plus separate OpenAI-compatible model server",
            "transport": "stdio (app host), HTTP inference API (model serving)",
            "verification": "conditional",
            "evidence": "Official LM Studio documentation states the app acts as an MCP host from 0.3.17 using Cursor-style mcp.json. "
            "OpenAI-compatible /v1/chat/completions supports custom tool calling but not MCP servers; "
            "LM Studio's native /api/v1/chat can attach configured MCP plugins with operator authentication/settings.",
            "config_format": "mcpServers JSON in LM Studio's mcp.json",
            "config_paths": ["~/.lmstudio/mcp.json"],
            "setup": copy.deepcopy(setup),
            "setup_snippet": {
                "mcpServers": {"tim-bridge": copy.deepcopy(setup)}
            },
            "notes": [
                "The model-serving endpoint is NOT an MCP client. Model serving, agent reasoning and tool execution stay separate.",
                "Use the LM Studio app's mcp.json for stdio MCP hosting; the local ~/.lmstudio/mcp.json was empty on this machine when checked.",
                "The reference harness uses LM Studio's OpenAI-compatible tool-calling API as the model, then executes the requested tools directly over MCP stdio.",
            ],
            "limitations": [
                "Requires LM Studio >= 0.3.17 for app-level MCP hosting.",
                "The API can only call mcp.json plugins when the required LM Studio server settings and authentication are enabled.",
                "Only remote MCP servers are supported for ephemeral per-request API MCPs.",
            ],
        },
        "temu-borg": {
            "name": "Temu Borg",
            "client_type": "desktop application",
            "transport": "unverified",
            "verification": "unverified",
            "evidence": "No verified stdio MCP client interface was confirmed for the current Temu Borg desktop tool-client interface on this machine.",
            "config_format": "unknown",
            "config_paths": [],
            "setup": copy.deepcopy(setup),
            "setup_snippet": {
                "mcpServers": {"tim-bridge": copy.deepcopy(setup)}
            },
            "notes": [
                "Use this profile only if the installed Temu Borg version exposes an operator-configurable stdio MCP server client.",
                "Do not treat an inference endpoint or an unrelated internal tool RPC as MCP compatibility.",
            ],
            "limitations": [
                "Unverified; no claim of MCP client compatibility is made.",
            ],
        },
    }


def list_profiles(launcher: str = DEFAULT_LAUNCHER) -> list[dict[str, Any]]:
    """Return every profile with its id, verification level and setup snippet."""
    return [
        {"id": key, **copy.deepcopy(value)}
        for key, value in _profiles(launcher).items()
    ]


def get_profile(name: str, launcher: str = DEFAULT_LAUNCHER) -> dict[str, Any]:
    """Return one profile by its stable id."""
    key = str(name or "").strip().lower().replace("_", "-")
    aliases = {
        "lmstudio": "lm-studio",
        "lm-studio-api": "lm-studio",
        "sourceforge": "source-forge",
        "generic": "generic-stdio",
        "temuborg": "temu-borg",
    }
    key = aliases.get(key, key)
    profiles = _profiles(launcher)
    if key not in profiles:
        raise KeyError(
            f"unknown profile {name!r}; available: " + ", ".join(sorted(profiles))
        )
    return copy.deepcopy(profiles[key])


def _secret_env_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in SECRET_KEY_MARKERS)


def validate_profile_config(
    name: str,
    path_or_dict: str | Path | dict[str, Any],
    *,
    launcher: str = DEFAULT_LAUNCHER,
) -> dict[str, Any]:
    """Validate a client config against a profile without writing anything.

    Checks: known profile, mcpServers structure, a non-empty command, read-only
    default, and no secret-looking environment values or command-line secrets.
    """
    errors: list[str] = []
    warnings: list[str] = []
    try:
        profile = get_profile(name, launcher)
    except KeyError as exc:
        return {
            "ok": False,
            "profile": name,
            "errors": [str(exc)],
            "warnings": [],
            "requires_approval_default": True,
        }
    source: str | None = None
    config: Any
    if isinstance(path_or_dict, (str, Path)):
        config_path = Path(path_or_dict).expanduser()
        source = str(config_path)
        if not config_path.is_file():
            return {
                "ok": False,
                "profile": profile["name"],
                "source": source,
                "errors": [f"config file not found: {config_path}"],
                "warnings": [],
                "requires_approval_default": True,
            }
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "profile": profile["name"],
                "source": source,
                "errors": [f"cannot parse JSON: {type(exc).__name__}: {exc}"],
                "warnings": [],
                "requires_approval_default": True,
            }
    elif isinstance(path_or_dict, dict):
        config = path_or_dict
    else:
        return {
            "ok": False,
            "profile": profile["name"],
            "errors": ["config must be a path or a JSON object"],
            "warnings": [],
            "requires_approval_default": True,
        }
    if not isinstance(config, dict):
        errors.append("config root must be a JSON object")
        servers: Any = None
    else:
        servers = config.get("mcpServers")
        if servers is None and isinstance(config.get("servers"), dict):
            warnings.append("found 'servers' instead of 'mcpServers'; confirm your client's schema")
            servers = config.get("servers")
        if not isinstance(servers, dict):
            errors.append("config needs an 'mcpServers' object")
    if isinstance(servers, dict):
        matched = [
            (server_name, server)
            for server_name, server in servers.items()
            if isinstance(server, dict)
            and (
                "bridge" in str(server_name).lower()
                or "tim" in str(server_name).lower()
                or str(server.get("command", "")).endswith("run_bridge.sh")
                or str(server.get("command", "")).endswith("tim-mcp-bridge")
            )
        ]
        if not matched and servers:
            # Validate every configured server's shape even if names differ.
            matched = [(str(k), v) for k, v in servers.items() if isinstance(v, dict)]
        if not matched:
            errors.append("no MCP server entry found in mcpServers")
        for server_name, server in matched:
            command = server.get("command")
            if not isinstance(command, str) or not command.strip():
                errors.append(f"{server_name}: missing non-empty command")
            elif "\n" in command or "\r" in command or "\x00" in command:
                errors.append(f"{server_name}: command contains control characters")
            elif any(part in command for part in (";", "|", "&&", "$(", "`")):
                errors.append(f"{server_name}: command contains shell metacharacters")
            args = server.get("args", [])
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                errors.append(f"{server_name}: args must be a list of strings")
            elif any(arg.lower() in {"--api-key", "--token", "--password"} for arg in args):
                errors.append(f"{server_name}: command-line credentials are not allowed in client config")
            env = server.get("env", {})
            if not isinstance(env, dict):
                errors.append(f"{server_name}: env must be an object")
                env = {}
            for key, value in env.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    errors.append(f"{server_name}: env keys and values must be strings")
                    continue
                if _secret_env_key(key):
                    errors.append(
                        f"{server_name}: env {key!r} looks like a secret; keep credentials out of MCP client configs"
                    )
                if any(marker in value.lower() for marker in ("bearer ", "sk-", "ghp_", "-----begin")):
                    errors.append(f"{server_name}: env {key!r} contains a credential-like value")
            read_only = str(env.get("BRIDGE_READ_ONLY", "true")).strip().lower()
            if read_only not in {"true", "1", "yes", "on"}:
                warnings.append(
                    f"{server_name}: BRIDGE_READ_ONLY is {env.get('BRIDGE_READ_ONLY')!r}; "
                    "the default profile is read-only and writes need an explicit operator decision"
                )
            kill_switch = str(env.get("BRIDGE_KILL_SWITCH", "false")).strip().lower()
            if kill_switch in {"true", "1", "yes", "on"}:
                warnings.append(f"{server_name}: BRIDGE_KILL_SWITCH is enabled; only bridge_health will answer")
            workspace = env.get("BRIDGE_WORKSPACE")
            if workspace and not isinstance(workspace, str):
                errors.append(f"{server_name}: BRIDGE_WORKSPACE must be a string")
    return {
        "ok": not errors,
        "profile": profile["name"],
        "source": source,
        "transport": profile["transport"],
        "verification": profile["verification"],
        "errors": errors,
        "warnings": warnings,
        "requires_approval_default": True,
    }


def build_doctor_report(
    workspace: str | Path | None = None,
    launcher: str | Path | None = None,
    *,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return the existing no-write doctor report plus profile summary.

    Delegates to :func:`bridge.doctor.build_report`; never creates files.
    """
    from .doctor import build_report

    ws = Path(workspace).expanduser() if workspace else None
    ln = Path(launcher).expanduser() if launcher else None
    dd = Path(data_dir).expanduser() if data_dir else None
    try:
        report = build_report(launcher=ln, workspace=ws, data_dir=dd)
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        report = {
            "ok": False,
            "doctor": True,
            "writes_performed": False,
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
            "checks": [],
        }
    return {
        "ok": bool(report.get("ok")),
        "writes_performed": bool(report.get("writes_performed", False)),
        "doctor": report,
        "profiles": [
            {
                "id": profile_id,
                "name": item["name"],
                "transport": item["transport"],
                "verification": item["verification"],
            }
            for profile_id, item in _profiles(str(launcher or DEFAULT_LAUNCHER)).items()
        ],
    }


__all__ = [
    "DEFAULT_LAUNCHER",
    "build_doctor_report",
    "get_profile",
    "list_profiles",
    "validate_profile_config",
]
