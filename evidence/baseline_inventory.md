# Phase 1 Baseline Inventory

- **Date:** 2026-12-05
- **Approved Host:** `livingroom-MS-7E51` (`localhost` / `127.0.0.1`)
- **OS:** `Ubuntu 26.04.1 LTS (Resolute Raccoon)`, Linux `7.0.0-44-generic x86_64`
- **Repository:** `/home/livingroom/JAWBS/tim-mcp-bridge`
- **Python:** `Python 3.14.4` (`/usr/bin/python3`), `uv 0.13.10`, `sqlite3 3.46.1`
- **Git:** `git version 2.53.0`
- **Node / npm:** `node v24.22.3`, `npm 11.19.1`
- **RAM / VRAM:** `29 GiB` RAM (`10 GiB` available), 2× `NVIDIA GeForce RTX 3050` (`6144 MiB` each)
- **LM Studio Installation:** `/opt/LM-Studio/lm-studio` (`0.4.29+2`), `lms` CLI commit `138dcff`
- **LM Studio Local Server Routes Verified Read-Only:**
  - `GET http://127.0.0.1:1234/v1/models` → `HTTP 200` (`1663` bytes; 14 models listed)
  - `GET http://127.0.0.1:1234/api/v0/models` → `HTTP 200` (`4544` bytes; includes `state: "loaded" | "not-loaded"`, `qwen3.5-9b` loaded)
  - `GET http://127.0.0.1:1234/api/v1/models` → `HTTP 200` (`9677` bytes)
- **LM Studio Client Wiring:** `NO` (`~/.lmstudio/mcp.json` untouched; `server_count: 0`)
- **Gemini CLI at Baseline:** Not yet installed (`command not found`) — scheduled for installation in Step 5.
- **Additional Audit Tools:** `ruff` installed in `.venv`; `bandit` and `pip-audit` not installed on host (recorded as unavailable for Stage 9).
