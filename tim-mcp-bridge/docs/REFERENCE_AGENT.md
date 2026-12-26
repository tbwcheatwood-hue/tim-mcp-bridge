# Reference LM Studio Agent Harness

`tim-mcp-bridge/scripts/lmstudio_reference_agent.py` is a small reference
client. It is not a desktop app and does not replace Source Forge or LM Studio
chat. It shows one complete integration path:

1. The model returns a structured tool request through LM Studio's
   OpenAI-compatible tool-calling API.
2. The harness executes that request through a real MCP stdio session to Tim's
   MCP Bridge.
3. The actual bridge result is fed back to the model as a tool message.
4. The model chooses the next action from that evidence.
5. On a disposable project the cycle covers read, plan, approved patch, test,
   correction and build.

## Check availability only

```bash
tim-mcp-bridge/scripts/lmstudio_reference_agent.py --check-only
```

This probes:

- `GET <base-url>/models` on LM Studio (default `http://127.0.0.1:1234/v1`).
- A real MCP initialize, `tools/list` and read-only `ide_read_file` against a
  temporary workspace and temporary data dir.

No model is called in `--check-only`. If LM Studio is not reachable, the JSON
report says `status: "unavailable"` and the process exits `2`. It never
substitutes a mock model and calls that success.

## Run the full live cycle

Load a tool-capable model in LM Studio, then run:

```bash
tim-mcp-bridge/scripts/lmstudio_reference_agent.py --model <loaded-model-id>
```

To test the checkout's bridge instead of the installed launcher, add
`--launcher /path/to/checkout/scripts/run_bridge.sh`.

Optional environment:

- `LMSTUDIO_BASE_URL` (default `http://127.0.0.1:1234/v1`)
- `LMSTUDIO_MODEL` (default first model returned by `/models`)
- `LM_API_TOKEN` (only if LM Studio authentication is enabled; never logged)

The harness creates a temporary disposable workspace outside the project. It
starts the bridge with read-only off, write allow limited to `demo`, and named
operations `test,type_check,build,lint,format_check`. The system prompt tells
the model that this disposable workspace is operator-authorized, so write and
execute tool calls pass `approve=true`. Nothing in the live workspace or live
data directory is changed.

The temporary project starts with a failing test (`add` returns `a + b + 1`).
A completed run requires observed evidence from real tool results:

- `ide_patch_apply` succeeded.
- `build_run` for `test` succeeded with exit code 0.
- `build_run` for `build` succeeded with exit code 0.
- The disposable file content now equals the fixed implementation.

If the model stops early or never calls the required tools, the report says
`status: "incomplete"` and lists the real events. If LM Studio returns an API
error, it says `lmstudio_error`. If the bridge launcher is missing, it says
`unavailable`.

## Live versus fixture

- Every event in `events` comes from a real `tools/call` response.
- `fixture` is always `false`.
- `live_model_tested` is `true` only after an actual LM Studio chat completion
  was used in the cycle.
- Automated pytest coverage only exercises `--check-only` against an
  unreachable base URL and marks the result unavailable. A real model test is
  reported separately and requires a loaded LM Studio model.

## Unresolved limitations

- The result depends on the loaded model's ability to use tools and follow the
  workflow; a small model may produce invalid tool arguments or stop early.
- The OpenAI-compatible `/v1/chat/completions` endpoint does not call MCP
  servers itself. The harness is the MCP client and bridge executor; LM Studio
  is the inference endpoint. Do not describe the inference API as an MCP
  client.
- The harness does not auto-retry denied operations or bypass bridge policy.
- Write/execute tools use the Bridge's per-call operator confirmation. Run the
  harness interactively in a foreground terminal so the operator can answer
  the challenge, or use a client channel that delivers elicitation to a human.
  A non-interactive run stops honestly with `OPERATOR_UNAVAILABLE`.
