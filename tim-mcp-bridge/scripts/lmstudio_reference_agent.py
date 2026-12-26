#!/usr/bin/env python3
"""Reference LM Studio agent loop for Tim's MCP Bridge.

This is a small integration harness, not a desktop app. It uses LM Studio's
OpenAI-compatible tool-calling API as the model and executes every requested
tool through a real MCP stdio session to the Bridge. The model serves tokens;
the Bridge executes tools. The inference endpoint is not treated as an MCP
client.

If LM Studio is unavailable, the harness reports ``status: unavailable`` and
does not substitute a mock model or claim success.

    scripts/lmstudio_reference_agent.py --check-only
    scripts/lmstudio_reference_agent.py --model local-model-id
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BRIDGE_ROOT = Path(__file__).resolve().parents[1]
SRC = BRIDGE_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bridge.wizard import MCPStdioClient, find_launcher  # noqa: E402

DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"
DEFAULT_MAX_TURNS = 32
DEFAULT_TOOL_TIMEOUT = 120.0
DEFAULT_HTTP_TIMEOUT = 120.0
MAX_TOOL_CONTENT_CHARS = 24_000
MAX_TOOL_RESULT_LOG_CHARS = 400

# Compact tool subset offered to the model; every call still goes to the real bridge.
REFERENCE_TOOL_SUBSET = (
    "bridge_health",
    "bridge_capabilities",
    "ide_list_projects",
    "ide_list_files",
    "ide_read_file",
    "ide_search_text",
    "ide_symbols",
    "ide_diagnostics",
    "ide_patch_preview",
    "ide_patch_apply",
    "ide_patch_undo",
    "build_plan",
    "build_adapters",
    "build_run",
    "ide_read_output",
)


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> tuple[int, Any]:
    data = None
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(4 * 1024 * 1024)
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read(8192).decode("utf-8", "replace") if exc.fp else ""
        return exc.code, {"error": f"HTTP {exc.code}", "body": body[:1000]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return status, {"error": "response was not JSON", "body": raw[:500].decode("utf-8", "replace")}
    return status, parsed


def _api_headers() -> dict[str, str]:
    token = os.environ.get("LM_API_TOKEN") or os.environ.get("LMSTUDIO_API_KEY") or ""
    if token.strip():
        return {"Authorization": f"Bearer {token.strip()}"}
    return {}


def check_lmstudio(base_url: str, timeout: float) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/models"
    status, payload = _http_json("GET", url, headers=_api_headers(), timeout=min(timeout, 15.0))
    if status != 200 or not isinstance(payload, dict):
        detail = payload.get("error") if isinstance(payload, dict) else "unexpected response"
        return {
            "available": False,
            "base_url": base_url,
            "reason": f"LM Studio model server not reachable at {url}: {detail}",
            "models": [],
        }
    raw_models = payload.get("data")
    models: list[str] = []
    if isinstance(raw_models, list):
        for item in raw_models:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                models.append(item["id"])
    return {
        "available": True,
        "base_url": base_url,
        "reason": None,
        "models": models,
        "model_count": len(models),
    }


def check_bridge_read(launcher: Path) -> dict[str, Any]:
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        return {"ok": False, "reason": f"bridge launcher missing or not executable: {launcher}"}
    with tempfile.TemporaryDirectory(prefix="bridge-reference-check-") as temp:
        temp_path = Path(temp)
        workspace = temp_path / "workspace"
        project = workspace / "probe"
        project.mkdir(parents=True)
        (project / "sample.txt").write_text("reference read check\n", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(temp_path / "data"),
            "BRIDGE_READ_ONLY": "true",
            "BRIDGE_WRITE_ALLOW": "",
            "BRIDGE_KILL_SWITCH": "false",
        }
        client = MCPStdioClient(launcher, env, cwd=workspace)
        try:
            client.start()
            init = client.initialize()
            tools = client.list_tools()
            read = client.call_tool("ide_read_file", {"path": "probe/sample.txt"})
            ok = (
                isinstance(init, dict)
                and len(tools) > 0
                and read.get("ok") is True
                and read.get("content") == "reference read check\n"
            )
            return {
                "ok": ok,
                "tool_count": len(tools),
                "read_sha256": read.get("sha256"),
                "reason": None if ok else "bridge read check failed",
            }
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        finally:
            client.close()


def _create_disposable_project(workspace: Path) -> dict[str, Any]:
    project = workspace / "demo"
    (project / "demo").mkdir(parents=True)
    (project / "tests").mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    (project / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (project / "demo" / "core.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b + 1\n",
        encoding="utf-8",
    )
    (project / "tests" / "test_core.py").write_text(
        "from demo.core import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    return {
        "project": "demo",
        "target_file": "demo/demo/core.py",
        "test_command": "pytest",
        "fixed_text": "def add(a: int, b: int) -> int:\n    return a + b\n",
    }


def _openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    by_name = {str(item.get("name")): item for item in tools if isinstance(item.get("name"), str)}
    for name in REFERENCE_TOOL_SUBSET:
        item = by_name.get(name)
        if item is None:
            continue
        schema = item.get("inputSchema") or item.get("input_schema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(item.get("description") or "")[:900],
                    "parameters": schema,
                },
            }
        )
    return converted


def _summarize_result(payload: dict[str, Any]) -> dict[str, Any]:
    summary = {
        "ok": payload.get("ok"),
        "keys": sorted(payload.keys())[:16],
    }
    if payload.get("ok") is False and isinstance(payload.get("error"), dict):
        summary["error_code"] = payload["error"].get("code")
        summary["error_message"] = str(payload["error"].get("message") or "")[:300]
    for key in ("exit_code", "status", "outcome", "patch_id", "plan_id", "task_id", "variant", "sha256", "path"):
        if key in payload:
            value = payload[key]
            summary[key] = value if not isinstance(value, str) else value[:120]
    if isinstance(payload.get("artifacts"), list):
        summary["artifacts"] = [
            {"path": item.get("path"), "exists": item.get("exists"), "sha256": item.get("sha256")}
            for item in payload["artifacts"][:6]
            if isinstance(item, dict)
        ]
    return summary


def run_reference_cycle(
    *,
    model: str,
    base_url: str,
    launcher: Path,
    max_turns: int,
    timeout: float,
    system_prompt: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    events: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="bridge-lmstudio-reference-") as temp:
        temp_path = Path(temp)
        workspace = temp_path / "workspace"
        workspace.mkdir()
        info = _create_disposable_project(workspace)
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "BRIDGE_WORKSPACE": str(workspace),
            "BRIDGE_DATA_DIR": str(temp_path / "data"),
            "BRIDGE_READ_ONLY": "false",
            "BRIDGE_WRITE_ALLOW": "demo",
            "BRIDGE_ALLOWED_OPERATIONS": "test,type_check,build,lint,format_check",
            "BRIDGE_KILL_SWITCH": "false",
            "PYTHONUNBUFFERED": "1",
        }
        client = MCPStdioClient(launcher, env, cwd=workspace)
        try:
            client.start()
            init = client.initialize()
            tools = client.list_tools()
            openai_tools = _openai_tools(tools)
            if not openai_tools:
                return {
                    "status": "bridge_error",
                    "fixture": False,
                    "live": False,
                    "reason": "bridge did not expose the expected reference tools",
                    "events": events,
                }
            prompt = system_prompt or (
                "You are a coding agent working through Tim's MCP Bridge over MCP stdio. "
                "Do not guess file contents: call tools and base every claim on tool results. "
                "Use ide_list_projects, ide_read_file, ide_patch_preview, ide_patch_apply, "
                "ide_diagnostics, build_plan and build_run. For ide_patch_apply and build_run "
                "pass approve=true: the operator authorized this disposable demo workspace. "
                "The test currently fails in demo. Read demo/demo/core.py, preview an exact "
                "replacement using its sha256, apply it with approve=true, run build_run test "
                "with approve=true, fix any failure, then run build_run build with approve=true. "
                "Do not finish while the test or build is failing. After the test passes you "
                "MUST call build_run(project='demo', operation='build', approve=true) and wait "
                "for exit_code 0 before your final message. Finish with a short report of "
                "actual exit codes and patch ids."
            )
            user_message = (
                "Fix the failing test in the disposable project 'demo' and verify it with a "
                "real test run and a build run through the Bridge tools."
            )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": prompt},
                {"role": "user", "content": user_message},
            ]
            final_message = ""
            turns = 0
            api_error: str | None = None
            chat_url = base_url.rstrip("/") + "/chat/completions"
            for _ in range(max_turns):
                turns += 1
                status, payload = _http_json(
                    "POST",
                    chat_url,
                    payload={
                        "model": model,
                        "messages": messages,
                        "tools": openai_tools,
                        "tool_choice": "auto",
                        "temperature": 0,
                    },
                    headers=_api_headers(),
                    timeout=timeout,
                )
                if status != 200 or not isinstance(payload, dict):
                    api_error = f"chat/completions failed (status={status}): {str(payload)[:300]}"
                    break
                choices = payload.get("choices")
                if not isinstance(choices, list) or not choices:
                    api_error = "chat/completions returned no choices"
                    break
                message = choices[0].get("message") if isinstance(choices[0], dict) else None
                if not isinstance(message, dict):
                    api_error = "chat/completions returned no message"
                    break
                tool_calls = message.get("tool_calls")
                assistant_entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": message.get("content"),
                }
                if isinstance(tool_calls, list) and tool_calls:
                    assistant_entry["tool_calls"] = tool_calls
                messages.append(assistant_entry)
                if not isinstance(tool_calls, list) or not tool_calls:
                    final_message = str(message.get("content") or "")
                    break
                for call in tool_calls:
                    if not isinstance(call, dict):
                        continue
                    call_id = str(call.get("id") or f"call-{turns}-{len(events)}")
                    function = call.get("function") if isinstance(call.get("function"), dict) else {}
                    name = str(function.get("name") or "")
                    raw_args = function.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            arguments = json.loads(raw_args) if raw_args.strip() else {}
                        except ValueError:
                            arguments = None
                    elif isinstance(raw_args, dict):
                        arguments = raw_args
                    else:
                        arguments = {}
                    if not name or not isinstance(arguments, dict):
                        result_payload = {
                            "ok": False,
                            "error": {
                                "code": "INVALID_TOOL_CALL",
                                "message": "model produced an invalid tool call",
                            },
                        }
                    else:
                        try:
                            result_payload = client.call_tool(
                                name, arguments, timeout=DEFAULT_TOOL_TIMEOUT
                            )
                        except Exception as exc:  # noqa: BLE001 - real bridge failure
                            result_payload = {
                                "ok": False,
                                "error": {
                                    "code": "BRIDGE_TOOL_ERROR",
                                    "message": f"{type(exc).__name__}: {exc}",
                                },
                            }
                    events.append(
                        {
                            "turn": turns,
                            "tool": name,
                            "arguments": {
                                key: (value[:200] if isinstance(value, str) else value)
                                for key, value in arguments.items()
                                if key not in {"new_content", "content", "new_text", "old_text", "diff"}
                            }
                            if isinstance(arguments, dict)
                            else {},
                            "result": _summarize_result(result_payload)
                            if isinstance(result_payload, dict)
                            else {},
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "name": name,
                            "content": json.dumps(result_payload)[:MAX_TOOL_CONTENT_CHARS],
                        }
                    )
            core_file = workspace / info["target_file"]
            try:
                final_core = core_file.read_text(encoding="utf-8")
            except OSError:
                final_core = None
            file_fixed = final_core == info["fixed_text"]
            test_ok = any(
                event["tool"] == "build_run"
                and event["result"].get("ok") is True
                and event["result"].get("exit_code") == 0
                and isinstance(event.get("arguments"), dict)
                and event["arguments"].get("operation") == "test"
                for event in events
            )
            apply_ok = any(
                event["tool"] == "ide_patch_apply" and event["result"].get("ok") is True
                for event in events
            )
            build_ok = any(
                event["tool"] == "build_run"
                and event["result"].get("ok") is True
                and event["result"].get("exit_code") == 0
                and isinstance(event.get("arguments"), dict)
                and event["arguments"].get("operation") == "build"
                for event in events
            )
            completed = bool(api_error is None and file_fixed and apply_ok and test_ok and build_ok)
            if api_error is not None:
                status_text = "lmstudio_error"
            elif completed:
                status_text = "completed"
            else:
                status_text = "incomplete"
            return {
                "status": status_text,
                "fixture": False,
                "live": True,
                "live_model_tested": True,
                "model": model,
                "base_url": base_url,
                "disposable_workspace": True,
                "turns": turns,
                "max_turns": max_turns,
                "bridge_initialize": {
                    "protocol": init.get("protocolVersion") if isinstance(init, dict) else None,
                    "server": (init.get("serverInfo") or init.get("server_info"))
                    if isinstance(init, dict)
                    else None,
                    "tool_count": len(tools),
                },
                "file_fixed": file_fixed,
                "patch_applied": apply_ok,
                "test_passed": test_ok,
                "build_passed": build_ok,
                "api_error": api_error,
                "final_message": final_message[:2000],
                "events": events,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:  # noqa: BLE001 - reported as a real failure
            return {
                "status": "error",
                "fixture": False,
                "live": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "events": events,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        finally:
            client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reference LM Studio model loop using a real MCP Bridge stdio session."
    )
    parser.add_argument("--check-only", action="store_true", help="probe LM Studio and Bridge without running a model")
    parser.add_argument("--model", default=os.environ.get("LMSTUDIO_MODEL", ""), help="LM Studio model id")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("LMSTUDIO_BASE_URL", DEFAULT_BASE_URL),
        help="OpenAI-compatible LM Studio base URL",
    )
    parser.add_argument("--launcher", default=None, help="bridge launcher path")
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT)
    args = parser.parse_args(argv)

    launcher = find_launcher(args.launcher)
    lm = check_lmstudio(args.base_url, args.timeout)
    if args.check_only:
        bridge = check_bridge_read(launcher)
        result = {
            "mode": "check-only",
            "status": "available" if (lm["available"] and bridge.get("ok")) else "unavailable",
            "fixture": False,
            "live_model_tested": False,
            "lm_studio": lm,
            "bridge": bridge,
            "note": "No model was called. A missing LM Studio model server is reported as unavailable, not mocked.",
        }
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "available" else 2

    bridge = check_bridge_read(launcher)
    if not lm["available"] or not bridge.get("ok"):
        result = {
            "mode": "full-cycle",
            "status": "unavailable",
            "fixture": False,
            "live": False,
            "live_model_tested": False,
            "lm_studio": lm,
            "bridge": bridge,
            "reason": lm["reason"] if not lm["available"] else bridge.get("reason"),
            "note": "Real-model cycle was not run. No mock result is substituted.",
        }
        print(json.dumps(result, indent=2))
        return 2

    model = args.model.strip()
    if not model:
        model = lm["models"][0] if lm["models"] else ""
    if not model:
        print(
            json.dumps(
                {
                    "mode": "full-cycle",
                    "status": "unavailable",
                    "fixture": False,
                    "live": False,
                    "live_model_tested": False,
                    "lm_studio": lm,
                    "bridge": bridge,
                    "reason": "LM Studio is reachable but exposes no models; load a model or pass --model",
                },
                indent=2,
            )
        )
        return 2

    result = run_reference_cycle(
        model=model,
        base_url=args.base_url,
        launcher=launcher,
        max_turns=max(1, min(args.max_turns, 60)),
        timeout=max(1.0, min(args.timeout, 600.0)),
    )
    result["mode"] = "full-cycle"
    print(json.dumps(result, indent=2))
    return 0 if result.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
