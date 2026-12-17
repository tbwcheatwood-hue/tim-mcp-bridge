# Memory Read-Only Policy and Proposal Opt-In

Read-only mode must not change user memory data. In the local MCP IDE backend,
`memory_records` and `memory_proposals` are only touched by the explicit memory
endpoints, and proposal creation is disabled by default even when writable mode
is on.

## Layers of protection

| Setting | Default | Effect |
| --- | --- | --- |
| `IDE_READ_ONLY` | `true` | Blocks `/api/memory/propose` with HTTP `423` and code `READ_ONLY` while read-only mode is on. |
| `BRIDGE_MEMORY_PROPOSE_ENABLED` | `false` | Separate, explicit opt-in for queueing proposals. When false, `/api/memory/propose` returns HTTP `423` and code `MEMORY_PROPOSE_DISABLED`, even when `IDE_READ_ONLY=false`. |

The two controls are independent. Enabling writes does not enable memory
proposal creation. To allow queue-only proposals, an operator must start the IDE
backend with both:

```bash
IDE_READ_ONLY=false BRIDGE_MEMORY_PROPOSE_ENABLED=true ./scripts/run_ide.sh
```

The effective opt-in is reported in `GET /api/health` (`policy.memory_propose_enabled`
and `features.memory_propose`), `GET /api/state`, and `GET /api/status`.

## Mutation behavior

- Read-only `GET /api/memory/search`, `GET /api/memory/get`, and
  `GET /api/memory/proposals` remain available and never mutate stored records
  or proposals.
- A denied proposal (read-only, or writable without the opt-in) does not create
  a proposal row and does not change `memory_records` or `memory_proposals`.
- A denied proposal records a redacted `DENY` audit event with code
  `READ_ONLY` or `MEMORY_PROPOSE_DISABLED`. The audit ledger is stored in the
  same SQLite file as memory, so the audit row is the only write.
- An authorized proposal (`IDE_READ_ONLY=false` plus
  `BRIDGE_MEMORY_PROPOSE_ENABLED=true`) inserts only a `status='pending'`
  proposal. It returns `committed: false` and never applies the change to
  `memory_records`. Approval remains a separate operator action.

## Tests

`tests/ide_server/test_memory.py` covers read-only denial, writable-without-opt-in
denial, preservation of existing proposals, read endpoints in read-only mode,
authorized queue-only proposals, environment parsing, and policy reporting.
