# AGENTS.md — working in JAWBS

`JAWBS` is a monorepo of separate, unrelated sub-projects that happen to share a
checkout. Nothing here is a single build: each sub-project has its own language,
toolchain and entry point, and is built and tested on its own terms.

The maintained sub-projects:

| Path | What it is | Toolchain |
| --- | --- | --- |
| `copper-eq/` | Copper EQ: Python DSP and audio UI (biquad filters, AutoEQ, controller, desktop app) | Python 3, pytest |
| `k80-investig/` | Tesla K80 / Linux GPU driver investigation: recorded diagnostic baselines and system-state logs | shell, gcc, markdown |
| `k80-investig-tools/` | Diagnostic tools that produce those baselines: CUDA/Vulkan/driver probes in C | gcc, CUDA, Vulkan |
| `evolutionary_tree_spiral/` | Evolutionary tree spiral: a self-contained HTML/JS canvas visualization | static HTML, no build |
| `tim-mcp-bridge/` | Local stdio MCP bridge exposing the workspace and IDE backend to Gemini CLI and Freebuff | Python 3, `mcp` SDK, pytest |

Other top-level directories are further, independent experiments; do not assume
one sub-project's conventions apply to another.

## Build, test, run

### `copper-eq/`

```bash
pytest copper-eq/tests/
# or, without pytest:
python3 -m unittest discover -s copper-eq/tests
```

Run from the repository root. The tests are the contract for the audio and UI
components, so a change to `src/copper_eq/` is not finished until they pass.

### `k80-investig-tools/`

Each tool builds to a single binary next to its source:

```bash
cd k80-investig-tools
gcc -O2 -Wall -Wextra -o k80_driver_test k80_driver_test.c -ldl -lm
gcc -O2 -Wall -Wextra -o vulkan_test vulkan_test.c -lvulkan
gcc -O2 -Wall -Wextra -o vulkan_enum vulkan_enum.c -ldl
```

Warnings are part of the build: `-Wall -Wextra` clean is the bar for a change.
`k80_cuda_test.cu` is compiled with `nvcc`; the committed `k80_kernels.ptx` is a
build artifact that is checked in on purpose so a machine without `nvcc` can
still load a kernel.

### `tim-mcp-bridge/`

```bash
cd tim-mcp-bridge
./.venv/bin/python -m pytest tests -q        # contract tests, real files/subprocesses
../scripts/run_bridge.sh --selftest         # print the tool surface and policy
../scripts/mcp_probe.py                     # real MCP handshake + real tool calls
../scripts/mcp_doctor.sh                    # bridge, protocol, policy, IDE, clients
```

Clients spawn `scripts/run_bridge.sh`, which sets `PYTHONPATH` and the
`BRIDGE_*` policy variables; never hard-code those in a client's MCP config
(Gemini blocks dangerous env overrides such as `PYTHONPATH`). The IDE backend in
`src/ide_server/` is served by the user unit `tim-mcp-ide.service` on
`127.0.0.1:8787`, and its suite runs with `.venv/bin/python -m pytest tests/ide_server`.

### `evolutionary_tree_spiral/`

Static assets — `evolutionary_tree_spiral.html` is self-contained and opens
directly in a browser. To serve it instead:

```bash
cd evolutionary_tree_spiral
python3 -m http.server
```

There is no bundler, no `package.json` and no dependency to install; a change
must keep working when the file is opened from `file://`.

## Conventions

### C diagnostic tools

- Stay dependency-light: reach for `dlopen`/`dlsym` against the system libraries
  the driver actually ships, or the standard library, before adding a library
  dependency. A probe that needs a build system to answer "is this driver
  working?" is the wrong shape.
- Return standard status codes so a shell caller can branch on them:
  `0` success, `1` test failure (the feature is present but the result is wrong),
  `2` missing hardware or driver (nothing to test).
- Print facts a baseline can be diffed on: one line per observation, include the
  driver/library version you observed, and never exit `0` when a check did not
  actually run.

### Investigation records in `k80-investig/`

- Baselines are structured and **immutable once recorded**: add a new dated
  record instead of editing an old one, so history stays comparable.
- Ship the system state the record was taken on (driver, kernel, GPU model,
  library versions) alongside the measurement, with a SHA256 checksum so a later
  reader can tell the log was not rewritten.

### `copper-eq/` Python

- Keep test coverage for the audio and UI components; a new DSP path or UI
  behaviour comes with a test.
- Do not introduce external runtime dependencies for the tests — the suite runs
  on the standard library plus what `pyproject.toml` already declares, with
  fakes in `tests/fakes.py` standing in for hardware.

## When you add a sub-project

Add it to the table above with its build and test commands. If a toolchain or
test runner changes in an existing sub-project, update this file in the same
commit: this document is the only place that records how these projects are run.
