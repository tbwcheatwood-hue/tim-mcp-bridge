# Bounded task output, log rotation and degraded health

## Task output limits

`ide_run_task` runs the child in a new session and reads stdout and stderr
concurrently with bounded tail buffers. Memory use stays bounded even when a
task prints many megabytes. The last `MAX_OUTPUT_CHARS` (20,000) characters of
each stream are kept so the useful final lines survive.

Each run record now reports:

| Field | Meaning |
| --- | --- |
| `status` | `completed`, `timed_out` or `command_missing` |
| `outcome` | `ok`, `nonzero_exit`, `timed_out` or `command_missing` |
| `exit_code` | process return code, or `null` on timeout/missing command |
| `nonzero_exit` | `true` when a completed process returned a nonzero code |
| `timed_out` | `true` when the task exceeded its time budget |
| `truncated` | `true` when either stream was truncated |
| `stdout_truncated` / `stderr_truncated` | per-stream truncation flags |
| `stdout` / `stderr` | bounded tail of each stream |
| `stdout_bytes` / `stderr_bytes` | total bytes emitted before tail clipping |

On a timeout the bridge sends `SIGTERM` to the task's process group, then
`SIGKILL` after a short grace period, reaps the child and returns the captured
tail. `ide_read_output` also reads only a bounded tail of a server log.

## Log size and rotation

New entries in `bridge_audit.jsonl` and `bridge_runs.jsonl` are checked against
`BRIDGE_LOG_MAX_BYTES` (default `2097152`, clamped to 256 bytes .. 64 MiB)
before append. If the active file plus the new line would exceed the limit, the
existing file is renamed to a unique preserved backup such as
`bridge_audit.jsonl.20261217T030000123456Z` and a fresh active file receives the
new line. Existing content is never truncated or rewritten.

## Audit write failures

Audit and run-log write failures are caught so a tool call still returns its
real result, but they are no longer silent. `bridge_health` reports
`"status": "degraded"` plus a concise `health` block; `bridge_capabilities`
includes the same `health` block:

```json
{
  "status": "degraded",
  "health": {
    "status": "degraded",
    "degraded": true,
    "audit_write_failures": 1,
    "run_log_write_failures": 0,
    "last_error": "IsADirectoryError: errno=21"
  }
}
```

The error summary contains only the exception class and errno. It never
includes file contents, paths or token-like material.
