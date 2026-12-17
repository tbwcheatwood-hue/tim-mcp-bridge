# Language and Framework Adapters

The bridge uses one shared adapter contract and typed task model for every
language. Adding a compiler does not add a new MCP tool. Adapters turn project
manifests into typed build/check tasks, and the build runner executes only
validated tasks with policy, approval, sandboxing and diagnostics.

## Shared contract

`bridge.contracts.AdapterContract` defines the flow:

1. **detect** — `detect(workspace_root, project_dir)` and `markers_present`
   inspect manifests and marker files only.
2. **probe** — `probe(project_dir)` returns `ToolchainStatus` entries by running
   only toolchain version commands. Missing tools are reported, not installed.
3. **list supported operations** — typed operations are `lint`, `format_check`,
   `type_check`, `test`, `build`, `package` and `preview`.
4. **discover tasks** — `tasks(workspace_root, project_dir)` returns
   `BuildTask` records without executing project code. Each task includes the
   argv list, working directory, optional `setup_argv`, `trusted`, `downloads`,
   `requires_approval`, timeout, artifact patterns and availability/reason.
5. **validate plan** — `validate_task(project_dir, task)` plus
   `AdapterRegistry.validate_task(task)` reject unknown operations, empty argv,
   shell control characters, unrestricted `sh -c`/`bash -c` commands, path
   escapes, bad artifact patterns, invalid env keys and unavailable toolchains.
6. **run and return diagnostics/artifacts** — the build runner executes a
   validated task, parses tool output into structured `Diagnostic` records and
   verifies declared artifact globs into `Artifact` records with size and
   SHA-256. Adapters never execute code during detection or discovery.

`AdapterRegistry(workspace_root)` exports:

- `detect_projects() -> list[ProjectInfo]` — recognizes root and nested projects
  (monorepos such as npm workspaces, package folders, Cargo workspaces and
  mixed-language trees) up to four directory levels. Protected/build folders
  such as `.git`, `.venv`, `node_modules`, `target`, `build` and `dist` are
  skipped. `ProjectInfo.nested` is true for nested project paths.
- `tasks(project=None, operation=None) -> list[BuildTask]` — filters by
  workspace-relative project and typed operation. Projects outside the
  workspace root are refused.
- `catalog() -> dict` — reports every adapter with `id`, `name`, `ecosystems`,
  `status`, `verification` map, probed `toolchains`, `operations`,
  `projects_detected`, and custom recipe source when applicable. It also
  includes the detected project summary and a status count summary.
- `validate_task(task) -> list[str]` — returns validation errors for a plan.

Convenience functions `detect_projects(workspace_root)`,
`tasks(workspace_root, project=None, operation=None)` and
`catalog(workspace_root)` build a registry for callers that do not keep one.

## Honest verification statuses

Every adapter/ecosystem reports one of:

| Status | Meaning |
| --- | --- |
| `verified` | Implemented and actually run by the adapter test suite on this platform. |
| `implemented_unverified` | Manifest discovery/probing is implemented, but a real build/test of that operation was not verified here. |
| `missing_toolchain` | Implemented, but a required executable is not installed on this machine. |
| `not_implemented` | Explicitly not implemented on this platform (for example Xcode on Linux). |

The catalog is computed at runtime from actual executable probes and the
built-in verification flags. It never claims a missing compiler is installed
and never claims an untested adapter is verified. Custom declarative recipes
are always `implemented_unverified`, `missing_toolchain` or
`not_implemented`, never `verified`.

Validated on this Linux x86_64 host during development:

- **verified**: Python (`pytest`, zipapp build), Node/npm JavaScript scripts
  (`node --test`, build script), C/C++ CMake build (`gcc`, `cmake`, `make`),
  Rust/Cargo offline build/test, Dart native executable compile, Flutter widget
  test/analyze/format on a real fixture (`flutter test`, `flutter analyze`,
  `dart format`), Bash syntax check (`bash -n`), PHP syntax check (`php -l`).
- **implemented_unverified**: TypeScript/React/Vue/Svelte/Electron markers,
  pnpm/Yarn/Bun package managers, static HTML/CSS preview, Flutter APK/AAB
  builds, Tauri, SQL disposable SQLite test runner, Perl, and declarative
  recipes.
- **Committed adapter fixtures** live under
  `tim-mcp-bridge/tests/fixtures/toolkit/{go_app,jvm_app,dotnet_app,flutter_app,recipe_app}`.
  Tests copy fixtures to temp directories, run real toolchains when present,
  and skip only when the toolchain is absent. Go, JVM and .NET fixture tests
  were added here but skipped on this host because their toolchains are not
  installed; those adapters stay honest as `missing_toolchain`/unverified. The
  declarative fixture recipe runs real Python tasks but stays
  `implemented_unverified` by contract.
- **missing_toolchain** examples on this host: Go, JVM (Java/Kotlin/Scala/
  Groovy, Maven/Gradle/sbt), .NET, Zig, Ruby, Lua, Elixir, Erlang, Haskell,
  OCaml, Julia, R, SwiftPM, Android Gradle, PowerShell, Lisp/SBCL, Fortran,
  COBOL.
- **not_implemented**: Xcode project builds on this non-macOS platform.

## Ecosystem coverage

| Ecosystem | Adapter | Operations / notes |
| --- | --- | --- |
| HTML/CSS, static sites | `static-web` | Detects `index.html`; preview operation served by the loopback preview runner. |
| JavaScript, npm, pnpm, Yarn, Bun | `node` | Reads `package.json` scripts; maps `lint`, `format:check`, `typecheck`, `test`, `build`, `pack`, `preview`/`dev`/`serve`. Package scripts are untrusted and require approval; scripts that mention install/fetch/download are marked `downloads=true`. |
| TypeScript, React, Vue, Svelte, Electron | `node` | Detected from `tsconfig.json` and package dependencies; `tsc --noEmit` fallback when no script exists. |
| Python environments and test runners | `python` | Uses project `.venv` or workspace `.venv` or the bridge interpreter. `test` runs pytest; `build` builds a zipapp when a package has `__main__.py`, else `python -m build` or compileall; lint/format/type tools are marked unavailable when not installed. |
| Bash / shell | `bash` | `bash -n` syntax check for project shell scripts. |
| PowerShell | `powershell` | Parser syntax check when `pwsh` is installed. |
| Rust / Cargo | `rust` | `cargo fmt --check`, `cargo clippy`, `cargo check`, `cargo test`, `cargo build`, `cargo package --offline`; artifact `target/debug/<bin>`; dependency downloads flagged when needed. |
| Go modules | `go` | `gofmt`, `go vet`, `go test ./...`, `go build ./...`, package output. |
| C/C++ CMake, Make, Meson | `cpp` | CMake uses configure `setup_argv` then build/test; Make targets are untrusted manifest scripts; Meson uses setup/compile/test/install. |
| Zig | `zig` | Declarative `zig build` / `zig build test` recipe. |
| Assembly | `assembly` | Declarative project-declared assembler recipe (`as`, optional `nasm`); custom toolchains can be added with a recipe. |
| JVM: Java, Kotlin, Scala, Groovy, Maven, Gradle, sbt | `jvm` | Reads `pom.xml`, `build.gradle(.kts)`, `build.sbt`; dependency downloads flagged. |
| .NET: C#, F#, VB.NET | `dotnet` | Reads `*.sln`, `*.csproj`, `*.fsproj`, `*.vbproj`; restore/build/test/pack/format; restore flagged as downloads. |
| Dart | `dart` | `dart analyze`, `dart format --check`, `dart test`, `dart compile exe` with artifact `build/<name>`. |
| Flutter | `dart` | `flutter analyze/test/build`; detected from `pubspec.yaml` `flutter` dependency/SDK. |
| Android Gradle | `android` | Declarative `./gradlew` test/assemble recipes; artifact glob `app/build/outputs/**/*`. |
| Swift/SwiftPM | `swift` | Declarative `swift build` / `swift test`. |
| Xcode | `xcode` | Explicit `not_implemented` on non-macOS; marker detection is retained for honest catalog reporting. |
| Tauri / Electron | `tauri`, `node` | Tauri declarative Rust build/dev recipe; Electron detected from package dependencies. |
| Ruby/Bundler, PHP/Composer, Lua, Elixir/Mix, Erlang/rebar3, Haskell/Cabal or Stack, OCaml/Dune, Julia, R | declarative recipes | Manifest markers, toolchain probes and typed operations; missing toolchains reported honestly. |
| SQL | `sql` | Runs project `.sql` files in order against an in-memory disposable SQLite database with Python's standard library. |
| Lisp, Perl, Fortran, COBOL, custom languages | declarative recipes | Built-in recipes plus operator JSON recipes; no new MCP tool needed. |

## Declarative adapter recipes

Set `BRIDGE_ADAPTERS_FILE` to a JSON file containing a list of recipes (or
`{"adapters": [...]}`). The file is loaded by `AdapterRegistry`; recipes cannot
override built-in adapter IDs, cannot claim `verified`, and cannot use a shell.
Relative manifest markers and artifact globs are validated against the project
directory.

```json
{
  "adapters": [
    {
      "id": "zlang",
      "name": "Z Language",
      "ecosystems": ["zlang"],
      "markers": ["zlang.json", "*.zl"],
      "toolchains": [
        {"name": "zlangc", "commands": ["zlangc"], "version_args": ["--version"], "required": true}
      ],
      "operations": {
        "lint": {"argv": ["zlangc", "--lint", "."], "label": "zlang lint", "trusted": true},
        "test": {"argv": ["zlangc", "test"], "label": "zlang test", "trusted": false, "downloads": false},
        "build": {
          "argv": ["zlangc", "build", "-o", "dist/app"],
          "setup_argv": ["{python}", "-c", "import os; os.makedirs('dist', exist_ok=True)"],
          "artifacts": ["dist/*"],
          "timeout_seconds": 180
        }
      }
    }
  ]
}
```

Allowed argv placeholders: `{python}`, `{project}`, `{project_dir}`,
`{workspace}`, `{name}`, `{artifact_dir}`. Operation keys are the typed
operations `lint`, `format_check`, `type_check`, `test`, `build`, `package`
and `preview`. Each recipe operation can be one object or a list of task
objects. Invalid JSON and duplicate IDs are rejected; unknown operation names
are ignored instead of creating a separate tool.

## Integration notes

- The build runner owns execution, sandboxing, output bounds, cancellation,
  structured diagnostics parsing and artifact verification. Adapters expose
  only typed plans and safe probe results.
- `BuildTask.setup_argv` is run before `argv` (for example CMake configure or
  `mkdir dist`). `BuildTask.artifacts` are workspace-relative glob patterns
  relative to the project directory.
- Tasks never run downloads implicitly. Explicit commands that fetch
  dependencies are marked `downloads=true` so the build runner requires
  approval.
