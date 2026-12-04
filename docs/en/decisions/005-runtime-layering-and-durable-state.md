# 005 — Runtime layering, extensibility boundaries, and durable state

[Decisions](README.md) · [Documentation](../README.md) · [简体中文](../../zh-CN/decisions/005-runtime-layering-and-durable-state.md)

**Status:** Accepted

## Context

A session runs model conversations, supervises work that can outlive a turn, and serves multiple interfaces. Session history, saved outputs, authorizations and diagnostics have distinct ownership and recovery requirements.

## Decision

- **Package boundaries.** Higher layers such as the CLI, extensions and harness depend on lower-level AI, agent and execution components. `tests/test_architecture_matrix.py` checks package and module imports. `AgentSession` composes the services, and extensions register capabilities through `ExtensionAPI`.
- **Core tools.** The session wires file operations, saved-output reads, `compact_context`, Shell and permission requests. Tool availability depends on the runtime role and active capabilities.
- **Optional extensions.** Virgo bundles `skills`, `ask_user`, `subagent`, `background`, `web`, `mcp` and `todo`. The first five IDs use their bundled implementations. For `mcp`, `todo` and custom IDs, trusted project files take precedence over user files and then the bundled implementation. The loader checks `extensions.<id>.enabled` before import. `--no-extensions` skips all optional sources. MCP loads its SDK when servers are configured.
- The session language belongs to the presentation layer. Virgo uses English for its model-facing instructions, tool declarations, and result text so a UI language switch keeps request content stable. User input, file contents, and external tools retain their original text.
- **Core-owned supervision**: `AgentSession` (composing `ToolRegistry` and `ModelRegistry`) and `JobManager` own session stores, lifecycle notifications, and process/job cleanup while `Runtime` executes conversations. The `background` and `subagent` extensions expose the corresponding tools and commands through `ExtensionAPI`.
- **Purpose-built, failure-isolated durable stores**:
  - **Sessions (`sessions/<workspace-slug>/<timestamp>_<id>/session.jsonl`)**: Append-only JSONL trees with file locking, automatic truncation of an incomplete unterminated trailing line on writable resume, and fail-closed `SessionSaveError` on broken persistence without discarding in-memory history. On append, an unterminated record is validated under the writer lock. If it is incomplete, the write fails and writable resume can repair the journal.
  - **Saved output (`<session-dir>/outputs/`).** The Broker owns the spool files and registry. Opaque `out_<12-hex>` IDs let a persisted session read its outputs after resume. `read_output` supports numbered line pages, tails and regex search. Short foreground commands keep their output in memory.
  - **Child traces (`<session-dir>/subagents/`).** `SubagentStore` keeps a journal for each reusable `agent_id`, including its model and read-only setting. The child journal is separate from the parent transcript and shares its session lifecycle. Foreground runs return directly. A background `job_id` identifies one run in the live supervisor.
  - **Diagnostics (`logs/diagnostics.sqlite3`).** `DiagnosticLog` keeps durable error records in a WAL-mode SQLite database independent of session saves. `/diagnostics` lets the user browse the records and inspect an error by ID.
  - **Saved grants (`permission-grants.sqlite3`)**: Single `resource_grants` table keyed by `(project, mode, resource, target)`.

## Tradeoffs and constraints

- **Lazy imports for heavy optional SDKs**: Built-in extensions or optional features must not degrade cold-start budgets when unconfigured.
- **No reverse imports into `harness` or `cli`**: Core policy, execution, sandbox, and agent packages must remain testable without constructing a TUI or full `AgentSession`.
- **Isolated failure domains**: Diagnostic logging failures must never break session persistence, and single-extension setup failures must roll back cleanly without crashing startup.

## Related

- [Architecture overview](../development/architecture.md)
- [Extensions](../guides/extensions.md)
- [Execution interface](../development/execution-interface.md)
