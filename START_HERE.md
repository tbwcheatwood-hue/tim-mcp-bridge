# START HERE — Antigravity + Freebuff + your IDE, connected

Everything on this page is already installed and configured on this computer.
You do not need to understand MCP to use it.

**Two commands you will use most:**

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/start_stack.sh         # start the IDE backend if needed, then health-check
```

```bash
./scripts/antigravity-bridge     # start Antigravity (Google's Gemini client) with the bridge
```

`./scripts/start_stack.sh status` checks without starting anything;
`./scripts/start_stack.sh stop` shuts the IDE backend down cleanly.

---

## 1. What is connected to what

```
Antigravity ──┐
             ├──> tim-bridge (MCP, stdio) ──> /home/livingroom/JAWBS
Freebuff  ───┘        64 tools                  (files, git, code intelligence, builds, jobs, artifacts)
                                    │
                                    └──> MCP IDE backend  http://127.0.0.1:8787
```

- **tim-bridge** is not a daemon. Antigravity and Freebuff each start it when
  they need it and it exits afterwards. There is nothing to keep running for the
  bridge itself.
- **The IDE backend** *is* a background service on port 8787. It serves
  `tim_lab_mcp_ide.html` and records every tool call in an audit log.

| Thing | Real value on this computer |
| --- | --- |
| Workspace root | `/home/livingroom/JAWBS` |
| Bridge launcher | `/home/livingroom/.local/bin/tim-mcp-bridge` (canonical: `/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh`) |
| Bridge code | `/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/` |
| Bridge interpreter | `/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/.venv/bin/python` |
| IDE backend URL | http://127.0.0.1:8787 |
| IDE service | `tim-mcp-ide.service` (systemd user unit) |
| IDE log | `/home/livingroom/tim-mcp-bridge/github-main/data/ide_service.log` |
| Google client in use | `agy` — Antigravity CLI at `~/.gemini/bin/agy` (self-updating; 1.5.26 now), signed in |
| Antigravity launcher | `/home/livingroom/tim-mcp-bridge/github-main/scripts/antigravity-bridge` |
| Antigravity MCP config | `~/.gemini/config/mcp_config.json` (server `tim-bridge`, enabled) |
| Freebuff config | `~/.agents/mcp.json` (server name `tim-bridge`) |
| Freebuff approvals | `~/.freebuff/mcp.json` (created by Desktop after you approve) |
| Protocol check | `scripts/mcp_probe.py` (real handshake + real tool calls) |
| Write switch | `scripts/mcp_write_toggle.sh` (OFF right now) |
| Start / stop helper | `scripts/start_stack.sh` (`up` / `status` / `stop`) |
| Audit log | `/home/livingroom/.local/share/tim-mcp-bridge/bridge_audit.jsonl` |
| Task results | `/home/livingroom/.local/share/tim-mcp-bridge/bridge_runs.jsonl` |

---

## 2. Which applications to open

1. **Terminal** — that is all Antigravity needs. Press `Ctrl+Alt+T`.
2. **Freebuff Desktop** — already open; nothing to do unless you restart it
   (see §7). It picks up `~/.agents/mcp.json` at startup.
3. **Your IDE page** (optional) — open http://127.0.0.1:8787 in any browser.
   The backend is already running; if the page does not load, run
   `systemctl --user start tim-mcp-ide`.

You do **not** need to open the "Gemini Freebuff Studio" Electron app. It is a
separate experiment and is not part of this setup.

---

## 3. Check that everything works

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/mcp_doctor.sh
```

You want the last line to be `RESULT: healthy`. It checks the bridge launcher,
the IDE service, Antigravity's server list and the Freebuff config.

Check the client's own server list:

```bash
~/.gemini/bin/agy mcp list
```

Expected:

```
NAME        TYPE   STATUS   COMMAND/URL
tim-bridge  stdio  enabled  /home/livingroom/.local/bin/tim-mcp-bridge
```

Prove the tools actually run (a `Connected` line alone does not):

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/mcp_probe.py
```

The last line must be `RESULT: handshake, discovery and every call succeeded`.
It spawns the bridge exactly like Antigravity does, runs the MCP handshake, lists all
64 tools and calls the read-only ones. Every value it prints came off the wire.

---

## 4. Using Antigravity with the bridge

Start it in the workspace and just ask:

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/antigravity-bridge
```

The prompts below name the tools, not the client, so they work unchanged.
Antigravity will ask your permission before it runs a bridge tool that changes
anything. Read the prompt and choose **Allow** (or **Allow once**). Choosing Deny
is always safe — the tool simply does not run.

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

Non-interactive one-shot (useful in scripts):

```bash
./scripts/antigravity-bridge -p "Use tim-bridge ide_status and report reachable + version"
```

`scripts/antigravity-bridge` starts `agy` in this workspace and pre-approves
**only the 13 read-only bridge tools** for the session. That matters in `-p`
(headless) mode, where `agy` cannot ask for permission and would otherwise deny
every MCP call. The four write/run tools are left out on purpose: a headless run
cannot use them, and an interactive run still asks. The bridge's own
`BRIDGE_READ_ONLY=true` gate stays as a second barrier.

> If Antigravity answers without calling a tool, say "use the tim-bridge MCP tool
> <name> now" — it sometimes tries to answer from context first.

---

## 5. Approving MCP permissions

There are two independent gates, on purpose:

1. **Antigravity's own confirmation** — the terminal prompt. This is Antigravity
   asking before it runs a tool. Prefer answering the prompt.
2. **The bridge's policy** — set in `~/.gemini/config/mcp_config.json` and
   `~/.agents/mcp.json`:
   - `BRIDGE_READ_ONLY=true` → write and run tools are refused outright.
   - `BRIDGE_READ_ONLY=false` → they still need `approve=true` on each call.
   - `BRIDGE_WRITE_ALLOW=mcp-integration-test` → writes are limited to that one
     project. Nothing else in the workspace can be written by the bridge.

**Current state: `BRIDGE_READ_ONLY=true`. Read-only is enforced and verified** —
a write attempt through MCP returns `{"code": "READ_ONLY"}`. The controlled
write path is *prepared but not activated*.

Manage it with one command instead of editing JSON by hand:

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/mcp_write_toggle.sh status    # what is in effect now
./scripts/mcp_write_toggle.sh disable   # always safe: back to read-only
```

To activate writes in the disposable project later (see §12):

```bash
./scripts/mcp_write_toggle.sh enable --i-authorize
```

Emergency stop for everything, without uninstalling anything:

```bash
python3 - <<'PY'
import json, pathlib
p = pathlib.Path.home()/".gemini/config/mcp_config.json"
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
tail -f /home/livingroom/tim-mcp-bridge/github-main/data/ide_service.log
```

**The bridge**: nothing to start. It runs inside Antigravity/Freebuff when needed.
To test it by hand:

```bash
/home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh --selftest
```

**Everything after a reboot**: the IDE service is enabled and starts when you log
in. Antigravity and Freebuff start the bridge on demand. To start and confirm in one
step, run `./scripts/start_stack.sh` (it reuses the running service instead of
starting a second copy, waits for `/api/health`, then runs the full check).

---

## 7. Freebuff side

Freebuff reads MCP servers from `~/.agents/mcp.json` at startup, and it is
already configured with `tim-bridge` in read-only mode. **One manual step is
still outstanding:** Desktop keeps its own approvals in `~/.freebuff/mcp.json`,
that file does not exist on this machine yet, so this Freebuff session has no
`tim-bridge` tools. It is not a configuration error — nothing starts until you
approve it once in the UI.

1. Left rail → **Integrations** → **Custom**.
2. `tim-bridge` shows as *Needs approval* → **Review**.
3. Choose **Run it and show me its tools**, then pick the tools it may use
   (*Safe only* leaves out the write/execute tools, which are refused anyway).
4. Ask in a chat: *"Use the tim-bridge MCP tool bridge_health and show the
   result."*

Freebuff's agent does not see all 64 tools at once: it has `search_mcp_tools`
to find a tool by description and `call_mcp_tool` to invoke one, and it re-checks
the permission on every call. Asking in plain language works.

- Desktop and the CLI share `~/.agents/mcp.json`, but `~/.freebuff/mcp.json` is
  Desktop-only state. The CLI trusts `~/.agents` without a prompt.
- Freebuff also has its own built-in file and terminal tools, so the bridge is
  mainly how it reaches the same *execution* results Antigravity sees.
- Both assistants work on the same folders. They do not control each other,
  and neither needs a second copy of a project.

---

## 8. Controlling your IDE through Antigravity

The IDE is reachable three ways, all backed by the same files:

| What you want | Ask Antigravity (via tim-bridge) | Or use directly |
| --- | --- | --- |
| See the IDE is alive | `ide_status` | http://127.0.0.1:8787 |
| List projects | `ide_list_projects` | IDE page → Projects |
| Browse files | `ide_list_files` | IDE page → Files |
| Read source | `ide_read_file` | IDE page → File viewer |
| Discover tasks | `ide_list_tasks` | — |
| Create/edit a file | `ide_write_file` (approve) | IDE page → editor |
| Run tests / tasks | `ide_run_task` (approve) | — |
| See results | `ide_read_output` | `~/.local/share/tim-mcp-bridge/bridge_runs.jsonl` |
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

---

## 9. Troubleshooting


| Symptom | Cause | Fix |
| --- | --- | --- |
| `agy mcp list` shows no `tim-bridge` | it was removed from Antigravity | re-add it: `~/.gemini/bin/agy mcp add --env BRIDGE_WORKSPACE=/home/livingroom/JAWBS --env BRIDGE_READ_ONLY=true --env BRIDGE_WRITE_ALLOW=mcp-integration-test --env BRIDGE_KILL_SWITCH=false --env BRIDGE_IDE_URL=http://127.0.0.1:8787 tim-bridge /home/livingroom/tim-mcp-bridge/github-main/scripts/run_bridge.sh` |
| `agy mcp list` says `Disconnected` | launcher not executable or venv deleted | `chmod +x scripts/run_bridge.sh`; check `/home/livingroom/tim-mcp-bridge/github-main/tim-mcp-bridge/.venv/bin/python` exists |
| `ide_status` → `reachable: false` | IDE service stopped | `systemctl --user start tim-mcp-ide` |
| Bridge answers `READ_ONLY` | read-only policy on | see §5 |
| Bridge answers `APPROVAL_REQUIRED` | `approve=true` missing | repeat the call with `approve=true` |
| Bridge answers `WRITE_SCOPE` | path outside `mcp-integration-test` | edit there, or add the project to `BRIDGE_WRITE_ALLOW` |
| Antigravity: `a tool required the "mcp" permission ... auto-denied` | headless `agy` cannot prompt for permission | use `./scripts/antigravity-bridge` (it passes the read-only allow-list), or add rules under `permissions.allow` |
| Antigravity: "no output produced" on a write tool | the launcher deliberately does not pre-approve write tools | that is the design; run interactively and answer the prompt, or enable writes (§12) |
| Antigravity: quota exhausted | weekly Gemini allowance on this account | `~/.gemini/bin/agy usage` shows what is left; wait for the reset |
| Antigravity never calls the tool | it answered from memory | say "use the tim-bridge MCP tool X now" |
| Freebuff shows no bridge tools | app started before config existed | quit Freebuff fully and reopen |
| Port 8787 already in use | another process took it | `ss -ltnp \| grep 8787` then stop that, or set `IDE_PORT` in the systemd unit |
| `agy mcp list` takes a long time | it spawns each server to test it | that is normal; the doctor allows 60 s |

If something is stuck, run `./scripts/mcp_doctor.sh` first — it names the failing
piece.

---

## 10. Reconnecting after a reboot

1. Log in (the IDE service starts automatically).
2. Open a terminal: `cd /home/livingroom/tim-mcp-bridge/github-main && ./scripts/mcp_doctor.sh`.
3. Start `./scripts/antigravity-bridge`. If it cannot see `tim-bridge`, run
   `~/.gemini/bin/agy mcp list` — it should list it as enabled.
4. If Freebuff was closed, open it and ask for `bridge_health`.

If the IDE service did not start after login:

```bash
systemctl --user enable --now tim-mcp-ide
```

---

## 11. Where things live

```
/home/livingroom/tim-mcp-bridge/github-main/
├── START_HERE.md                     ← this file
├── FREEBUFF_MAINTENANCE_PROMPT.md    ← paste into Freebuff for upkeep
├── scripts/run_bridge.sh             ← MCP launcher (clients spawn this)
├── scripts/start_stack.sh            ← start / status / stop helper
├── scripts/run_ide.sh                ← IDE backend launcher
├── scripts/mcp_doctor.sh             ← health check
├── scripts/mcp_probe.py              ← real MCP handshake + tool calls
├── scripts/antigravity-bridge        ← Antigravity CLI with the read-only bridge tools pre-approved
├── scripts/mcp_write_toggle.sh       ← controlled write access (OFF)
├── data/                             ← IDE log, memory db and archived logs (ignored)
└── .secrets/                         ← local secrets and legacy unit copies (ignored)
```

Active bridge evidence (`bridge_audit.jsonl` and `bridge_runs.jsonl`) lives in
`~/.local/share/tim-mcp-bridge/`.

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
| `ide_start_server` | start a dev server there, logging under `$BRIDGE_DATA_DIR/servers/` |
| `ide_stop_server` | stop a server the bridge started |

Every one of them also still needs `approve=true` on the individual call, so
there are three gates in total: your activation of write mode, Antigravity's own
confirmation prompt, and `approve=true`.

**To turn it on** (this is the only step you need to authorize):

```bash
cd /home/livingroom/tim-mcp-bridge/github-main
./scripts/mcp_write_toggle.sh enable --i-authorize
```

Then quit and reopen Antigravity and Freebuff so they restart the bridge, and try:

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
