# Architecture overview

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/development/architecture.md)

Virgo organizes statically visible imports into package layers under `src/virgo/`. These boundaries support separate implementation and testing of model adapters, the agent loop, execution guardrails, and the session harness. Session tests cover runtime wiring, callbacks, and shared resources.

The main agent can use `history_search` (supporting optional `ignore_case`, `offset`, and `limit`) to find user and assistant text on its own branch, including messages before compaction. `history_read` pages through a match by persistent entry ID. Tool output remains available through `read_output`.

Set `scope="tool_results"` to search stored tool receipt text. An exact `tool_name` filter implies that scope. Matches include the tool call ID and any recorded `output_id`; use `history_read` for the receipt and `read_output` for the retained log.
The system prompt’s `Platform` line includes the OS name, release, and CPU architecture of the running Virgo process.

## Package layers

| Layer | Packages / modules | Primary responsibility |
| --- | --- | --- |
| **0. Leaf foundations** | `_gitignore`, `_win32`, `paths`, `i18n`, `diagnostics`, `execution_policy` | Policy-safe `.gitignore` matching with POSIX character classes via `pathspec.GitIgnoreSpec` and its Python regex backend, shared Win32 bindings, configuration paths, cross-platform file locking (`file_lock`/`locked_file`), startup-language lookup, session-scoped localization (`en`, `zh-CN`), no-I/O error capture and redaction, and deny-first `PermissionPolicy` / built-in execution modes with zero sandbox or harness imports |
| **1. Contracts, processes & core** | `execution_types`, `process`, `ai`, `agent` | Execution data/error contracts (`ExecutionContext`, `ProcessRequest`, `ProcessHandle`), POSIX `HostProcess` and Windows `WindowsProcess` primitives, unified streaming LLM adapters (`anthropic`, `openai`, `openai-responses`, `openai-codex`, `faux`), OAuth/API auth, model catalog, and stateless `run_loop` / `Agent` / `AgentTool` orchestration (including bounded parallel execution of non-sequential tool batches) |
| **2a. Execution leaves** | `file_access`, `output_store`, `sandbox` | Mutually independent Broker file I/O (`O_NOFOLLOW` + atomic `os.replace`), session-persisted Broker output storage (`OutputStore`), and native OS sandbox adapters (`bubblewrap`, macOS Seatbelt, Windows Standard AppContainer) |
| **2b. Execution facade & tools** | `execution`, `tools` | Composition facade (`HostContext`, `SandboxContext`, `SandboxExecutor`, `is_windows_sandbox_supported`, `default_execution_mode`) and built-in tool implementations (`fs/`, `shell_env`/`shell`/`shell_diagnostics`/`bash`, `output`, `web`, `web_fetch`) |
| **3. Session harness** | `harness` | `AgentSession` (composing `ToolRegistry` and `ModelRegistry`), `Runtime`, `EventBus`/`ExtensionAPI` (including generic request preparers/fallbacks), JSONL `SessionStore`, `ModeExecutionProvider`, `ResourceApprovals`/`ResourceRules`, `high_risk` checks, Core-owned `JobManager`, SQLite `DiagnosticLog`, settings/trust loading, unified three-layer context compaction (`CompactionController` + `compaction_records`), prompt assembly, explicit-capability `UI` interface, and slash commands |
| **4. Capabilities** | `extensions` | Eight bundled extensions loaded through `setup(api)` (`diagnostic_get`, `skills`, `ask_user`, `subagent`, `background`, `web`, `mcp`, `todo`) |
| **5. Presentation** | `cli`, `__main__` | Entry point (`virgo.cli.main:main`), plain REPL, Textual full-screen TUI (`cli/tui/`), and print/JSON output UI |

File grep and saved-output search share match context and bounded excerpts in `tools.output_text`. File permissions stay with the file tools. `tools.read_output` owns saved-record paging, byte ranges and continuation cursors. The runtime and fullscreen transcript share the persisted stream format in `harness.transcript_records`.

Built-in tools with static descriptions use `AgentTool.builtin`. Their owning modules declare argument types, limits, required fields, and execution behavior. The English tools catalog supplies labels and descriptions, including nested property descriptions. Each request receives a copy of the declared schema. Virgo writes its system instructions, recovery prompts, tool feedback, and job notifications in English. The session translator formats interface text, including the choices shown by `ask_user`.

### Dependency invariants

Enforced via AST checks in `tests/test_architecture_matrix.py` and `tests/harness/test_permission_modes_e2e.py`. The import extractor covers `Import` and `ImportFrom`, including function-local and `TYPE_CHECKING` statements; it does not resolve dynamic imports or callback/shared-state dependencies:

- **Imports must be acyclic**: The runtime package graph and module graph are acyclic; the module graph also remains acyclic with `TYPE_CHECKING` edges included. Top-level and function-local runtime imports follow the package layer order, and Layer 0 additionally forbids upward `TYPE_CHECKING` imports. The `virgo.harness.contracts` Layer-3 protocols have no sibling imports.
- **Pure policy and core leaves**: `virgo.execution_policy` never imports `virgo.sandbox`, `virgo.execution`, or `virgo.harness` (Windows sandbox capability probing lives in `virgo.execution`). `virgo.ai` and `virgo.agent` do not import `execution*`, `process`, `file_access`, `output_store`, `sandbox`, `tools`, `harness`, `extensions`, or `cli`.
- **Selected peer import boundaries**: Peer AI provider families (`anthropic` vs OpenAI family vs `faux`), execution leaf components (`file_access`, `output_store`, `sandbox`), built-in tool families (`fs`, `shell`/`bash`, `web`, `web_fetch`), and peer extensions have no cross-family runtime imports in the extracted graph.
- **Explicit cross-boundary contracts**: The checked in-repository extensions use `ExtensionAPI` without direct `api.session` or private `runtime._*`/`session._*` access; trusted third-party Python extensions are not confined by this source scan. `ShellSelection` receives an optional `BackgroundLauncher` pushed from `JobManager`, which resolves default shells via an injected callback. Request-extension fallback uses `ExtensionAPI.add_request_fallback(..., matches=...)`. Runtime checks whether provider-hosted work has started before invoking any registered fallback handler; a failed request with started hosted work is not automatically replayed. Diagnostic-query declarations supply eligible names; new tool-result, pending, checkpoint, and background projections select a name from the current runtime's exposed tools. This does not rewrite historical references. `cli` uses public `AgentSession`/`Runtime` facades (`observe_events`, `attach_ui`/`detach_ui`, `cancel_signal`, `has_runnable_wakeups`, `run_concurrent_command`).

[`harness/extensions.py`](../../../src/virgo/harness/extensions.py) dynamically loads extensions as part of composition. Such loading is outside the import extractor. See [functional requirements](functional-requirements.md) for expected behavior and [functional acceptance](functional-acceptance.md) for behavioral evidence and its limits.

## Core tools and optional extensions

The session assembles core tools directly and loads optional extensions according to settings.

| Tier | Wiring & inventory | Disabling & overriding | Failure isolation |
| --- | --- | --- | --- |
| **Core tools** | Registered directly in `AgentSession.__init__` (via `harness/core_tools.py`, `harness/execution.py`, and `harness/shell_commands.py`): `current_time` (host local date and time with UTC offset), `session_info`, `compact_context`, `history_search`, `history_read`, `read`, `write`, `edit`, `glob`, `grep`, `present_file` (displays the verified absolute path of a readable local file), `read_output`, `bash`/`powershell`, and `request_permissions` (hidden automatically when interactive escalation is unavailable) | Cannot be overridden by filename | Core initialization errors fail startup |
| **Optional extensions** | `load_extensions()` loads bundled, user, and trusted project extensions through `setup(api)` | `extensions.<id>.enabled` selects individual IDs and `--no-extensions` skips all. Custom files may override `mcp`, `todo`, and user-defined extensions | Failed setup rolls back its registrations. With `background` disabled, Shell and subagent tools omit background arguments |

For each model request, Virgo checks the successful results still visible since the last user message. When a call repeats the same arguments and returns identical plain text of at least 512 characters, the model can receive a reference to the earlier full result. Each call still executes and the session journal retains its output. The request also includes the exit code of a successful foreground shell command and the reported duration of tools that took at least ten seconds.

The built-in MCP extension publishes tools and manages reconnects. Its `config` module validates endpoints and computes approval fingerprints, `connection` owns the SDK session and in-flight calls, and `transport` owns HTTP connections and Host process pipes. When a server returns both a summary and structured fields, the model receives both. If a text block already contains the same JSON object, Virgo sends one copy.

Each full-screen conversation owns its pending approvals, input forms and the request currently on screen. When the composer becomes available, the oldest pending approval takes precedence. The bridge owns worker responses and cancellation.

The fullscreen `@` picker keeps one recursive workspace index in memory. Reopening a name search checks the workspace, protected paths, directory metadata and Git ignore inputs before reusing it. A truncated scan or an ignore input reached through a symbolic link requires a fresh walk. The index contains names and directory flags. Run `uv run --no-sync python ci/measure_path_completion.py` to measure matching, editor-to-options latency and the following screen refresh on a 50,000-file tree.

## Runtime supervision and task isolation

When an assistant response ends with `length` before a tool call, the loop continues a visible fragment or asks for a concise answer or tool call. If the latter request also yields only whitespace or reasoning, the loop can ask for a smaller, verifiable step when tools are available. Otherwise it ends with `length`. The existing limit of two automatic continuations still applies. Explicit user input starts a fresh recovery sequence. On the last allowed turn, the agent leaves steering and follow-up messages queued for the caller to deliver in a later run.

- **`AgentSession` and `Runtime`**: `AgentSession` owns user settings, mode selection, extensions, durable stores, and the Core `JobManager`, while `Runtime` runs individual model conversations (main session and delegated subagents).
- **Immutable execution context**: Every task captures its originating `HostContext` or `SandboxContext` along with its `ExecutionOrigin` (anchored at the active branch leaf). Child subagents and background jobs inherit that captured context and branch accounting even if the user switches mode, branch, or active UI session later.
- **Core-owned job supervision**: `JobManager` owns background job lifecycle, completion notifications, and cleanup; the `background` and `subagent` extensions only expose model tools (`job_list`, `job_output`, `job_input`, `job_kill`, `agent`, `agent_send`, `agent_list`) and `/jobs` / `/subagents`. High-risk checks on process-scoped extension tools (such as `job_input`) use the generic `AgentTool.risk_input` hook rather than hardcoding extension names in `harness/execution.py`.

A background Shell command returns a `job_id` and an `output_id` for its live stdout/stderr. `job_output` shows the captured byte count and a bounded tail. While the shell is running, subsequent inspections report how many bytes arrived since the previous inspection. A zero-byte change returns the output ID and completion reminder without repeating the tail. `read_output` can page or search the same log while the process runs. A running background subagent reports how many tool results this run has returned and the latest observed tool request or result. Its final answer or failure is delivered at completion. Background jobs deliver completion once. A Shell launch with `yield_time` can claim completion in its receipt. Shell yield and input receipts share a forward byte cursor. The tail inspection and completion notification are independent of that cursor. Omitting `wait` from `job_output` returns a snapshot immediately. A positive `wait` waits for completion for up to 600 seconds and leaves the job running if the wait expires. The Shell command has its own optional `timeout`, with a foreground default of 300 seconds and no default deadline in the background. Pass a list of job IDs in `id` to wait for any completion under one shared timeout. The result lists all selected jobs already finished. Use a single ID to read output. Pending user input to the originating conversation ends a single-job or group wait early with `wait_ended: "user_input"`. The jobs continue running and the queued message is delivered after the tool batch.

A job ID identifies one launch and expires with its supervising process. After reopening Virgo, use the saved `output_id` to read a retained log.

Each subagent can use up to `subagents.maxTurns` assistant turns per run (default 20) and `subagents.maxTotalTurns` across all runs of the same `agent_id` in a session (default 40). Compaction and session resume preserve the count. Each run captures a bounded, read-only `<originating_user_instructions>` block from the originating branch's user messages (preserving pre-compaction messages and head/tail excerpts of oversized messages) into the child's system prompt so user-level prohibitions bind the child without copying parent assistant turns or tool outputs. The block holds up to eight excerpts. The 2,000 estimated tokens available for the block cover the escaped JSON, framing text, and any omission note.

At creation, each child locks the provider/model ID selected by user-level `subagents.model` or inherited from the originating parent. Its trace preserves that choice across reuse and resume. For a trace that predates model locks, reuse takes the model from the first recorded assistant reply with a provider and model ID, or pins the reusing parent’s model if the trace has no such reply. Retries and all child compaction requests use the locked model. Each run validates explicit `subagents.effort` against the locked model. With no override, the child inherits a compatible parent effort or uses its model’s default.

Passing `read_only=true` on `agent` restricts the child to read-only non-shell tools (`side_effect="read"`, excluding `request_permissions`), monotonically narrows sandboxed execution contexts to read-only file access, and locks that mode across reuse and session resume. Each sandbox tool call looks up session and saved grants under the originating permission mode. For a read-only child, file grants contribute only read access and grants for shell network access or mutating external tools are excluded.

Foreground delegation returns the child's answer and reusable `agent_id`. A long answer keeps its ID in the first view and can be read in full through `read_output`. A background launch labels both the reusable agent and the job for this run. Long completion notifications preview the beginning and include both the current `job_id` and an `output_id` that remains readable when a persisted session is reopened. The child’s run journal supplies the turn count on success and recent tool results on failure or cancellation, including paths reported by successful edits and writes before context compaction. A stop request on a terminal job returns its final state.

The Anthropic adapter completes a message on `message_stop`, even if the HTTP connection stays open. The Chat Completions adapter classifies DeepSeek’s `insufficient_system_resource` and `aborted` finish reasons as retryable provider interruptions. Responses and Codex classify an explicit `context_length_exceeded` error as overflow. Once provider-hosted work has started, the runtime surfaces the failure and skips automatic replay.

The Codex account adapter shares a session HTTP connection pool across requests. It replays only the `__oailb` and `__cflb` routing cookies for the same account, origin and exact endpoint path. Turn state is further scoped to the runtime. Each I/O task reads its own HTTPS event stream and closes the response. A terminal protocol event can arrive before HTTP EOF; on normal completion the adapter briefly drains the trailing chunk/EOF within a bounded cancel-aware window so the keep-alive connection can be reused, and waits for cleanup before returning the result or completing cancellation.

## Local state layout

By default, Virgo stores user state under `~/.virgo` (overrideable via `VIRGO_HOME`):

| Path | Purpose |
| --- | --- |
| `settings.json`, `auth.json`, `mcp.json` | User settings, OAuth/API credentials, and user MCP server definitions |
| `AGENTS.md`, `SYSTEM.md`, `APPEND_SYSTEM.md` | User-level prompt context and system prompt overrides (`SYSTEM.md` replaces only the `main` identity; `AGENTS.md` and `APPEND_SYSTEM.md` apply to both `main` and subagents) |
| `extensions/`, `skills/`, `prompts/` | User Python extensions, `SKILL.md` skills, and Markdown slash-command templates |
| `sessions/<workspace-slug>/` | Append-only JSONL session trees (`session`, `message`, `compaction`, `model_change`, `leaf`, `custom` records) under collision-free, length-bounded workspace slugs (`<name>-<12-hex-sha256>`) with cross-platform file locking and incomplete-tail recovery on resume. The picker and workspace switch reuse validated catalog metadata after hashing the locked file. Resuming from disk reads the current journal and builds the runtime's branch |
| `<session-dir>/outputs/` | Broker-private `OutputStore` spools (`out_<12-hex>`, searchable / tail / line- or UTF-8-aligned byte-paged inspection via `read_output`, cleaned on session trash) |
| `logs/diagnostics.sqlite3` | WAL-mode durable diagnostic error store (isolated from session saves; runtime-scoped evidence exposed to the model via `diagnostic_get`) |
| `permission-grants.sqlite3` | Saved **Always allow** resource grants (`resource_grants` table keyed by `(project, mode, resource, target)`) |

SessionStore owns the directory containing session.jsonl, outputs/ and subagents/. The catalog skips older flat journals. Resuming reuses the directory and trash moves it as a unit.

The main agent can use `session_info` to obtain the same session ID and transcript path as `/session`. A memory-only conversation returns a null path. It also reports the model context window and estimated remaining tokens, both null when the window is unknown.

Main model requests append a `custom/request_header` before adapter dispatch on first use (including resume) and whenever the resolved configuration changes. It records provider, model, API, requested/wire/effective reasoning effort and output limits. Usage remains on the assistant message.

On native Windows, AppContainer session lease journals live separately under `%LOCALAPPDATA%\Virgo\sandbox-sessions\` (overrideable via `VIRGO_WINDOWS_SANDBOX_STATE_DIR`). Normal shutdown and stale-session recovery use the same teardown order. They revoke command and root grants before restoring protected paths, then remove the drive mapping and profile. A cleanup failure leaves the journal available for recovery.

See also: [Execution interface](execution-interface.md) · [Native execution & performance acceptance](execution-acceptance.md) · [Architectural decisions](../decisions/README.md)

## Evaluation telemetry

Comparative live model evaluations use the same model and reasoning effort in both arms, including compaction and fallback calls. Freeze both revisions, fixtures, and acceptance criteria before measuring. Verify the dispatched model and effort at the provider boundary.

Print mode (`-p --format json`) appends a versioned `run_telemetry` record after shutdown. It observes model dispatch attempts at the provider boundary through the unified AI streaming interface, including subagents, retries and compaction, independently of stored conversation history. HTTP attempts enter telemetry when the constructed request reaches the transport's request hook. Each call has an ID, purpose, agent, provider, API, model, effort, duration, stop reason and provider-reported usage (or null fields). Faux calls are synthetic and have no reported tokens. Input counts include cache reads and writes; reasoning is a subset of output when reported. Costs are not inferred. The local tool call count includes rejected calls; the execution count excludes those that did not start. Provider-hosted tools are outside these local counts. An incomplete or missing final record cannot establish complete trial totals. Setup and execution times measure session creation and prompt processing in the CLI, not the entire external trial. The existing session-history usage remains a separate UI estimate.

Every JSON line carries a process-level `run_id`, a sequential `seq`, and monotonic `elapsed_s` measured from initialization of the print UI. Model attempts emit `model_attempt_start` and then either `model_call_start` with `model_call_end` at dispatch and completion, or `model_attempt_end` if dispatch was never reached. A call ID identifies one request, while `model_call_id` and `attempt` link retries of a logical call. Committed prune and summary operations emit separate `compaction` events. Abrupt termination can leave an attempt or request open. Timing intervals use one process's clock.

On a dispatched HTTP request, `model_call_start.output_budget` records the output-limit field and integer value from the final provider request parameters. A request with no output limit has null `field` and `value`. Synthetic calls have a null budget. Each entry in `run_telemetry.model_calls` retains the same observation.

VIRGO_EVAL_ARTIFACTS selects the artifact root. Settings, credentials and the diagnostic database stay in VIRGO_HOME. With --no-session, an explicit artifact root retains outputs in runs/<id>/ without a conversation journal. Ordinary memory-only runs discard temporary output on shutdown.

Every saved conversation records HTTP bodies under `responses/<attempt-id>.<response-number>.body`. Evaluation runs with `--no-session` capture bodies under their run directory. Ordinary `--no-session` disables capture. The file contains HTTP content-decoded bytes, including SSE framing. Each chunk is flushed before SDK parsing. A killed process can leave an incomplete event. Bodies may contain sensitive model output and are created with private permissions.

Each attempt writes a `custom/model_attempt_start` to the originating conversation before dispatch. The `attempt_id` identifies its body files and matches the print event ID. Retries share a logical `model_call_id` and use fresh attempt IDs. HTTP responses within one attempt are numbered from one. A `custom/model_attempt_end` reports the observed stop reason. A missing end record leaves the outcome unknown.
