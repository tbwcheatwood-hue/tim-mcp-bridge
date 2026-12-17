# START HERE — Freebuff + your IDE, connected

Everything on this page is already installed and configured on this computer.
You do not need to understand MCP to use it.

**Two lines you will use most:**

```bash
cd /home/livingroom/JAWBS
./scripts/mcp_doctor.sh          # "is everything working?"
```

```bash
freebuff                         # start Freebuff with the bridge available
```

---

## 1. What is connected to what

```
Freebuff  ───> tim-bridge (MCP, stdio) ───> /home/livingroom/JAWBS
                      33 tools                (files, git, tasks, servers)
                                    │
                                    └──> MCP IDE backend  http://127.0.0.1:8787
```

- **tim-bridge** is not a daemon. Freebuff starts it when it needs it and it
  exits afterwards. There is nothing to keep running for the bridge itself.
- **The IDE backend** *is* a background service on port 8787. It serves
  `tim_lab_mcp_ide.html` and records every tool call in an audit log.

| Thing | Real value on this computer |
| --- | --- |
| Workspace root | `/home/livingroom/JAWBS` |
| Bridge launcher | `/home/livingroom/JAWBS/scripts/run_bridge.sh` |
| Installed launcher | `/home/livingroom/.local/bin/tim-mcp-bridge` |
| Bridge code | `/home/livingroom/JAWBS/tim-mcp-bridge/` |
| Bridge interpreter | `/home/livingroom/JAWBS/tim-mcp-bridge/.venv/bin/python` |
| IDE backend URL | http://127.0.0.1:8787 |
| IDE service | `tim-mcp-ide.service` (systemd user unit) |
| IDE log | `/home/livingroom/JAWBS/data/ide_service.log` |
| Freebuff config | `~/.agents/mcp.json` (server name `tim-bridge`) |
| Freebuff approvals | `~/.freebuff/mcp.json` (created by Desktop after you approve) |
| Protocol check | `scripts/mcp_probe.py` (real handshake + real tool calls) |
| Write switch | `scripts/mcp_write_toggle.sh` (OFF right now) |
| Audit log | `/home/livingroom/JAWBS/data/bridge_audit.jsonl` |
| Task results | `/home/livingroom/JAWBS/data/bridge_runs.jsonl` |

---

## 2. Which applications to open

1. **Freebuff Desktop** — already open; nothing to do unless you restart it
   (see §6). It picks up `~/.agents/mcp.json` at startup.
2. **Your IDE page** (optional) — open http://127.0.0.1:8787 in any browser.
   The backend is already running; if the page does not load, run
   `systemctl --user start tim-mcp-ide`.

You do **not** need to open the "Gemini Freebuff Studio" Electron app. It is a
separate experiment and is not part of this setup.

---

## 3. Check that everything works

```bash
cd /home/livingroom/JAWBS
./scripts/mcp_doctor.sh
```

You want the last line to be `RESULT: healthy`. It checks the bridge launcher,
the IDE service and the Freebuff config.

Prove the tools actually run (a `Connected` line alone does not):

```bash
cd /home/livingroom/JAWBS
./scripts/mcp_probe.py
```

The last line must be `RESULT: handshake, discovery and every call succeeded`.
It spawns the bridge exactly like Freebuff does, runs the MCP handshake, lists
all 33 tools and calls the read-only ones. Every value it prints came off the
wire.

---

## 4. Using Freebuff with the bridge

Open Freebuff in the workspace and just ask. Freebuff will ask your permission
before it runs a bridge tool that changes anything. Read the prompt and choose
**Allow** (or **Allow once**). Choosing Deny is always safe — the tool simply
does not run.

Useful example prompts (paste them as they are):

```
Use tim-bridge: call bridge_health and tell me the policy and IDE reachability.
```

```
Use tim-bridge: call ide_list_projects, then ide_list_tasks for copper-eq.
```

```
Use tim-bridge: read copper-eq/README.md through ide_read_file and summarise the
first section. Quote the sha256 it returns.
```

```
Use tim-bridge: create a file mcp-integration-test/notes.md with a short summary
of this repo. Pass approve=true.
```

```
Use tim-bridge: run the pytest task in copper-eq with approve=true and show me
the pytest summary line and exit code.
```

> If Freebuff answers without calling a tool, say "use the tim-bridge MCP tool
> <name> now".

---

## 5. Approving MCP permissions

There are two independent gates, on purpose:

1. **Freebuff's own confirmation** — the approval prompt. This is Freebuff
   asking before it runs a tool. Prefer answering the prompt.
2. **The bridge's policy** — set in `~/.agents/mcp.json`:
   - `BRIDGE_READ_ONLY=true` → write and run tools are refused outright.
   - `BRIDGE_READ_ONLY=false` → they still need `approve=true` on each call.
   - `BRIDGE_WRITE_ALLOW=mcp-integration-test` → writes are limited to that one
     project. Nothing else in the workspace can be written by the bridge.

**Current state: `BRIDGE_READ_ONLY=true`. Read-only is enforced and verified** —
a write attempt through MCP returns `{"code": "READ_ONLY"}`. The controlled
write path is *prepared but not activated*.

Manage it with one command instead of editing JSON by hand:

```bash
cd /home/livingroom/JAWBS
./scripts/mcp_write_toggle.sh status    # what is in effect now
./scripts/mcp_write_toggle.sh disable   # always safe: back to read-only
```

To activate writes in the disposable project later (see §11):

```bash
./scripts/mcp_write_toggle.sh enable --i-authorize
```

Emergency stop for everything, without uninstalling anything:

```bash
python3 - <<'PY'
import json, pathlib
p = pathlib.Path.home()/".agents/mcp.json"
cfg = json.loads(p.read_text())
cfg["mcpServers"]["tim-bridge"]["env"]["BRIDGE_KILL_SWITCH"] = "true"
p.write_text(json.dumps(cfg, indent=2) + "\n")
print("kill switch engaged")
PY
```

Remove that key (set it to `"false"`) to undo it.

---

## 6. Start and stop the pieces

**The IDE backend** (the only long-running part):

```bash
systemctl --user status  tim-mcp-ide     # is it running?
systemctl --user restart tim-mcp-ide     # restart it
systemctl --user stop    tim-mcp-ide     # stop it
journalctl --user -u tim-mcp-ide -n 30   # recent log lines
tail -f /home/livingroom/JAWBS/data/ide_service.log
```

**The bridge**: nothing to start. It runs inside Freebuff when needed.
To test it by hand:

```bash
/home/livingroom/JAWBS/scripts/run_bridge.sh --selftest
```

**Everything after a reboot**: the IDE service starts automatically when you log
in. Freebuff starts the bridge on demand. Just run `./scripts/mcp_doctor.sh` to
confirm.

---

## 7. Freebuff side

Freebuff reads MCP servers from `~/.agents/mcp.json` at startup. It is already
configured with `tim-bridge` in read-only mode.

- **First time / after editing that file:** quit Freebuff completely
  (`Ctrl+Q` or ✕ in the tray) and reopen it, then ask:
  *"Use the tim-bridge MCP tool bridge_health and show the result."*
- Freebuff also has its own built-in file and terminal tools, so the bridge is
  mainly how it reaches the same *execution* results the IDE sees.
- Freebuff Desktop keeps its own approvals in `~/.freebuff/mcp.json`. That file
  only appears after you approve the server once in **Integrations → Custom →
  Review → "Run it and show me its tools"**. Its absence means "not approved
  yet", not "misconfigured".

---

## 8. Controlling your IDE through Freebuff

The IDE is reachable two ways, both backed by the same files:

| What you want | Ask Freebuff (via tim-bridge) | Or use directly |
| --- | --- | --- |
| See the IDE is alive | `ide_status` | http://127.0.0.1:8787 |
| List projects | `ide_list_projects` | IDE page → Projects |
| Browse files | `ide_list_files` | IDE page → Files |
| Read source | `ide_read_file` | IDE page → File viewer |
| Discover tasks | `ide_list_tasks` | — |
| Create/edit a file | `ide_write_file` (approve) | IDE page → editor |
| Run tests / tasks | `ide_run_task` (approve) | — |
| See results | `ide_read_output` | `data/bridge_runs.jsonl` |
| Git status / diff | `ide_git_status`, `ide_git_diff` | `git status` |
| Start a dev server | `ide_start_server` (approve) | — |
| Stop it | `ide_stop_server` (approve) | — |

Example:

```
Use tim-bridge: ide_list_tasks for mcp-integration-test, then ide_start_server
with the task that serves the app, on port 8080, approve=true. Report the pid and
run_id.
```

(Cursor is also installed at `/usr/bin/cursor`, but the MCP IDE above is the IDE
the bridge drives; it needs no extra software.)

## 9. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Freebuff shows no bridge tools | app started before config existed | quit Freebuff fully and reopen; approve the server in Integrations → Custom |
| `ide_status` → `reachable: false` | IDE service stopped | `systemctl --user start tim-mcp-ide` |
| Bridge answers `READ_ONLY` | read-only policy on | see §5 |
| Bridge answers `APPROVAL_REQUIRED` | `approve=true` missing | repeat the call with `approve=true` |
| Bridge answers `WRITE_SCOPE` | path outside `mcp-integration-test` | edit there, or add the project to `BRIDGE_WRITE_ALLOW` |
| Port 8787 already in use | another process took it | `ss -ltnp \| grep 8787` then stop that, or set `IDE_PORT` in the systemd unit |

If something is stuck, run `./scripts/mcp_doctor.sh` first — it names the failing
piece.

---

## 10. Reconnecting after a reboot

1. Log in (the IDE service starts automatically).
2. Open a terminal: `cd /home/livingroom/JAWBS && ./scripts/mcp_doctor.sh`.
3. Open Freebuff and ask for `bridge_health`.

If the IDE service did not start after login:

```bash
systemctl --user enable --now tim-mcp-ide
```

---

## 11. Where things live

```
/home/livingroom/JAWBS/
├── START_HERE.md                     ← this file
├── FREEBUFF_MAINTENANCE_PROMPT.md    ← paste into Freebuff for upkeep
├── scripts/run_bridge.sh             ← MCP launcher (clients spawn this)
├── scripts/run_ide.sh                ← IDE backend launcher
├── scripts/mcp_doctor.sh             ← health check
├── scripts/mcp_probe.py              ← real MCP handshake + tool calls
├── scripts/mcp_write_toggle.sh       ← controlled write access (OFF)
├── tim-mcp-bridge/src/bridge/        ← the bridge (server.py, workspace.py)
├── tim-mcp-bridge/tests/             ← bridge tests
├── data/bridge_audit.jsonl           ← every bridge tool call, allow or deny
└── data/bridge_runs.jsonl            ← every task run and its output
```

---

## 12. Authorizing write access (optional, currently OFF)

Everything above works **read-only**. The bridge will not create, change or
delete a file, and will not run a task, until you say so.

**What write access would allow** — only inside one disposable folder:

```
/home/livingroom/JAWBS/mcp-integration-test
```

| Tool | What it does when write access is on |
| --- | --- |
| `ide_write_file` | create/overwrite a file in that folder |
| `ide_run_task` | run a discovered task (e.g. `pytest`) there |
| `ide_start_server` | start a dev server there, logging to `data/servers/` |
| `ide_stop_server` | stop a server the bridge started |

Every one of them also still needs `approve=true` on the individual call, so
there are three gates in total: your activation of write mode, Freebuff's own
confirmation prompt, and `approve=true`.

**To turn it on** (this is the only step you need to authorize):

```bash
cd /home/livingroom/JAWBS
./scripts/mcp_write_toggle.sh enable --i-authorize
```

Then quit and reopen Freebuff so it restarts the bridge, and try:

```
Use tim-bridge: ide_write_file on mcp-integration-test/notes.md with the content
"# Notes\n", approve=true. Then ide_read_file it back and show the sha256.
```

**To turn it off again** (safe at any time):

```bash
./scripts/mcp_write_toggle.sh disable
```

Neither command widens the folder scope. To allow a second project you must also
add its name to `BRIDGE_WRITE_ALLOW`; the toggle keeps that value pinned to
`mcp-integration-test` on purpose.
