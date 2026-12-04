# Architecture overview

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/development/architecture.md)

Virgo organizes statically visible imports into package layers under `src/virgo/`. These boundaries support separate implementation and testing of model adapters, the agent loop, execution guardrails, and the session harness. Session tests cover runtime wiring, callbacks, and shared resources.

The system prompt’s `Platform` line includes the OS name, release, and CPU architecture of the running Virgo process.

## Package layers

| Layer | Packages / modules | Primary responsibility |
| --- | --- | --- |
| **0. Leaf foundations** | `_gitignore`, `_win32`, `paths`, `i18n`, `diagnostics`, `execution_policy` | Policy-safe `.gitignore` matching with POSIX character classes, shared Win32 bindings, configuration paths, cross-platform file locking (`file_lock`, in-place `locked_file`, and atomic-replace `sidecar_lock`), startup-language lookup, session-scoped localization (`en`, `zh-CN`), no-I/O error capture and redaction, and deny-first `PermissionPolicy` / built-in execution modes with zero sandbox or harness imports |
| **1. Contracts, processes & core** | `execution_types`, `process`, `ai`, `agent` | Execution data/error contracts (`ExecutionContext`, `ProcessRequest`, `ProcessHandle`), POSIX `HostProcess` and Windows `WindowsProcess` primitives, unified streaming LLM adapters (`anthropic`, `openai`, `openai-responses`, `openai-codex`, `faux`), OAuth/API auth, model catalog, and stateless `run_loop` / `Agent` / `AgentTool` orchestration (including bounded parallel execution between sequential calls in a model reply) |
| **2a. Execution leaves** | `file_access`, `output_store`, `sandbox` | Mutually independent Broker file I/O (`O_NOFOLLOW` + atomic `os.replace`), session-persisted Broker output storage (`OutputStore`), and native OS sandbox adapters (`bubblewrap`, macOS Seatbelt, Windows Standard AppContainer) |
| **2b. Execution facade & tools** | `execution`, `tools` | `HostContext`, `SandboxContext` and `SandboxExecutor` compose the execution backends. `fs/`, `shell`/`bash`, `shell_diagnostics`, `output`/`output_text`/`read_output`, `web` and `web_fetch` implement the tool contracts. |
| **3. Session harness** | `harness` | `AgentSession` (composing `ToolRegistry` and `ModelRegistry`), `Runtime`, `EventBus`/`ExtensionAPI` (including generic request preparers/fallbacks), JSONL `SessionStore`, `ModeExecutionProvider`, `ResourceApprovals`/`ResourceRules`, `high_risk` checks, Core-owned `JobManager`, SQLite `DiagnosticLog`, settings/trust loading, unified three-layer context compaction (`CompactionController` + `compaction_records`), prompt assembly, explicit-capability `UI` interface, and slash commands |
| **4. Capabilities** | `extensions` | Seven bundled extensions register through `setup(api)` (`skills`, `ask_user`, `subagent`, `background`, `web`, `mcp`, `todo`). |
| **5. Presentation** | `cli`, `__main__` | Entry point (`virgo.cli.main:main`), plain REPL, Textual full-screen TUI (`cli/tui/`), and print/JSON output UI |

`tools.output_text` supplies text budgets and search excerpts. `tools.read_output` pages saved records by line. The runtime and fullscreen transcript share the persisted stream format in `harness.transcript_records`.

Built-in tools with static descriptions use `AgentTool.builtin`. Their owning modules declare argument types, limits, required fields, and execution behavior. The English tools catalog supplies labels and descriptions, including nested property descriptions. Each request receives a copy of the declared schema. Virgo writes its system instructions, recovery prompts, tool feedback, and job notifications in English. The session translator formats interface text, including the choices shown by `ask_user`.

### Dependency invariants

Enforced via AST checks in `tests/test_architecture_matrix.py` and `tests/harness/test_permission_modes_e2e.py`. The import extractor covers `Import` and `ImportFrom`, including function-local and `TYPE_CHECKING` statements; it does not resolve dynamic imports or callback/shared-state dependencies:

- **Imports must be acyclic**: The runtime package graph and module graph are acyclic; the module graph also remains acyclic with `TYPE_CHECKING` edges included. Top-level and function-local runtime imports follow the package layer order, and Layer 0 additionally forbids upward `TYPE_CHECKING` imports. The `virgo.harness.contracts` Layer-3 protocols have no sibling imports.
- **Pure policy and core leaves**: `virgo.execution_policy` never imports `virgo.sandbox`, `virgo.execution`, or `virgo.harness` (Windows sandbox capability probing lives in `virgo.execution`). `virgo.ai` and `virgo.agent` do not import `execution*`, `process`, `file_access`, `output_store`, `sandbox`, `tools`, `harness`, `extensions`, or `cli`.
- **Selected peer import boundaries**: Peer AI provider families (`anthropic` vs OpenAI family vs `faux`), execution leaf components (`file_access`, `output_store`, `sandbox`), built-in tool families (`fs`, `shell`/`bash`, `web`, `web_fetch`), and peer extensions have no cross-family runtime imports in the extracted graph.
- **Cross-boundary contracts** use `ExtensionAPI` for bundled integrations and public `AgentSession` / `Runtime` methods for the CLI. `ShellSelection` receives an optional background launcher, and `JobManager` resolves the default Shell through an injected callback. Request fallback checks whether provider-hosted work has started before invoking an extension handler.

[`harness/extensions.py`](../../../src/virgo/harness/extensions.py) dynamically loads extensions as part of composition. Such loading is outside the import extractor. See [functional requirements](functional-requirements.md) for expected behavior and [functional acceptance](functional-acceptance.md) for behavioral evidence and its limits.

## Core tools and optional extensions

In Workspace-Edit, the default main-agent registry contains 18 tools with the bundled extensions enabled, one available Shell and no configured external tools. Each request advertises the tools available to its role, UI, permission mode and web backend.

| Registration | Default main tools | Availability |
| --- | --- | --- |
| Session core (10) | `read`, `write`, `edit`, `glob`, `grep`, `present_file`, `read_output`, `compact_context`, `request_permissions`, and one of `bash` or `powershell` | `compact_context` requires enabled compaction. `request_permissions` requires interactive escalation. |
| Bundled extensions (8) | `ask_user`, `agent`, `job_output`, `job_list`, `job_kill`, `todo_write`, `web_search`, `web_fetch` | `ask_user` requires an interactive UI. Hosted web capabilities can replace the corresponding client tools. Configured MCP servers can add tools. |

`extensions.<id>.enabled` controls each extension. `--no-extensions` skips all optional implementations. A failed setup rolls back that extension’s registrations. `ai/validate.py` checks and coerces the schema subset used by built-in tools. Extended JSON Schema keywords pass through local validation for the external tool or MCP server to enforce.

Text `read` pages display `line:hh|text`. Content matches from `grep` display `path:line:hh|excerpt`. `edit` checks each `start` and optional inclusive `end`, or `after`, against the same original snapshot before applying `content`. For directory searches, file-only `glob` and `grep` can use system `rg` when the directory contains no read-denied roots. A policy-checked Python implementation handles other targets and fallback. See the [execution interface](execution-interface.md).

For repeated successful calls with the same arguments and identical plain-text blocks totaling at least 512 characters, the provider request can refer to the earlier visible result. Each call executes and the session journal retains its result.

The built-in MCP extension publishes tools and manages reconnects. Its `config` module validates endpoints and computes approval fingerprints, `connection` owns the SDK session and in-flight calls, and `transport` owns HTTP connections and Host process pipes. When a server returns both a summary and structured fields, the model receives both. If a text block already contains the same JSON object, Virgo sends one copy.

Each full-screen conversation owns its pending approvals, input forms and the request currently on screen. When the composer becomes available, the oldest pending approval takes precedence. The bridge owns worker responses and cancellation.

The fullscreen `@` picker keeps one recursive workspace index in memory. Reopening a name search checks the workspace, protected paths, directory metadata and Git ignore inputs before reusing it. A truncated scan or an ignore input reached through a symbolic link requires a fresh walk. The index contains names and directory flags. Run `uv run --no-sync python ci/measure_path_completion.py` to measure matching, editor-to-options latency and the following screen refresh on a 50,000-file tree.

## Runtime supervision and task isolation

When an assistant response ends with `length` before a tool call, the loop continues a visible fragment or asks for a concise answer or tool call. If the latter request also yields only whitespace or reasoning, the loop can ask for a smaller, verifiable step when tools are available. Otherwise it ends with `length`. The existing limit of two automatic continuations still applies. Explicit user input starts a fresh recovery sequence. On the last allowed turn, the agent leaves steering and follow-up messages queued for the caller to deliver in a later run.

- **`AgentSession` and `Runtime`**: `AgentSession` owns user settings, mode selection, extensions, durable stores, and the Core `JobManager`, while `Runtime` runs individual model conversations (main session and delegated subagents).
- **Immutable execution context**: Every task captures its originating `HostContext` or `SandboxContext` along with its `ExecutionOrigin` (anchored at the active branch leaf). Child subagents and background jobs inherit that captured context and branch accounting even if the user switches mode, branch, or active UI session later.
- **Job supervision.** `JobManager` supervises background Shell and subagent runs, delivers completion to the originating conversation and handles cleanup. The user can inspect jobs with `/jobs` and reusable children with `/subagents`.

`bash` or `powershell` accepts `command`, `workdir`, `timeout` and, on the main agent with background execution enabled, `background`. Foreground calls return the command result. For a recognized sandbox failure, `shell_diagnostics.py` compares the command and its output with the effective policy, appends a hint and records it in `details["boundary"]["hint"]`. A background launch returns a `job_id` and an `output_id` for its combined stdout and stderr.

`job_list`, `job_output` and `job_kill` operate on both kinds of background job. `job_output` with one ID shows a Shell tail or child progress/result. A list of IDs returns completed and pending jobs. A positive `wait` of up to 600 seconds ends when any selected job finishes, the deadline expires, the call is cancelled or user input arrives.

A job ID identifies one launch and expires with its supervising process. After reopening Virgo, use the saved `output_id` to read a retained log.

Each child inherits the parent’s model-request budget and cancellation. Its prompt includes up to eight excerpts from the originating branch’s user messages. A persistent child conversation can resume after a run ends, including after compaction or session resume.

At creation, each child locks the provider/model ID selected by user-level `subagents.model` or inherited from the originating parent. Its trace preserves that choice across reuse and resume. For a trace that predates model locks, reuse takes the model from the first recorded assistant reply with a provider and model ID, or pins the reusing parent’s model if the trace has no such reply. Retries and all child compaction requests use the locked model. Each run validates explicit `subagents.effort` against the locked model. With no override, the child inherits a compatible parent effort or uses its model’s default.

Passing `read_only=true` on `agent` restricts the child to read-only non-shell tools (`side_effect="read"`, excluding `request_permissions`), monotonically narrows sandboxed execution contexts to read-only file access, and locks that mode across reuse and session resume. Each sandbox tool call looks up session and saved grants under the originating permission mode. For a read-only child, file grants contribute only read access and grants for shell network access or mutating external tools are excluded.

Foreground `agent` returns the child’s answer and reusable `agent_id`. With `background=true`, the launch receipt includes the `agent_id` and the `job_id` for this run. Long background answers have an `output_id` in the completion notification. On child failure or cancellation the result includes recent tool outcomes when available.

The Anthropic adapter completes a message on `message_stop`, even if the HTTP connection stays open. The Chat Completions adapter classifies DeepSeek’s `insufficient_system_resource` and `aborted` finish reasons as retryable provider interruptions. Responses and Codex classify an explicit `context_length_exceeded` error as overflow. Once provider-hosted work has started, the runtime surfaces the failure and skips automatic replay.

The Codex account adapter shares a session HTTP connection pool across requests. It replays only the `__oailb` and `__cflb` routing cookies for the same account, origin and exact endpoint path. Turn state is further scoped to the runtime. Each I/O task reads its own HTTPS event stream and closes the response. A terminal protocol event can arrive before HTTP EOF; on normal completion the adapter briefly drains the trailing chunk/EOF within a bounded cancel-aware window so the keep-alive connection can be reused, and waits for cleanup before returning the result or completing cancellation.

## Local state layout

By default, Virgo stores user state under `~/.virgo` (overrideable via `VIRGO_HOME`):

| Path | Purpose |
| --- | --- |
| `settings.json`, `auth.json`, `mcp.json` | User settings, OAuth/API credentials, and user MCP server definitions. Changes to settings and credentials lock `settings.lock` and `auth.lock` respectively across the read, merge, and atomic replacement |
| `AGENTS.md`, `SYSTEM.md`, `APPEND_SYSTEM.md` | User-level prompt context and system prompt overrides (`SYSTEM.md` replaces only the `main` identity; `AGENTS.md` and `APPEND_SYSTEM.md` apply to both `main` and subagents) |
| `extensions/`, `skills/`, `prompts/` | User Python extensions, `SKILL.md` skills, and Markdown slash-command templates |
| `sessions/<workspace-slug>/` | Append-only JSONL session trees (`session`, `message`, `compaction`, `model_change`, `leaf`, `custom` records) under length-bounded workspace slugs (`<name>-<24 hex digits of SHA-256>`) with cross-platform file locking and incomplete-tail recovery on resume. Empty-session removal and appends to potentially empty journals share a stable lock in the workspace session directory. The picker and workspace switch reuse validated catalog metadata after hashing the locked file. Resuming from disk reads the current journal and builds the runtime's branch |
| `<session-dir>/outputs/` | Private `OutputStore` records. `read_output` takes an `output_id` with a 1-based `offset` and a line count `limit`, or `tail` for the last lines. `pattern` and `ignore_case` search full lines. Ordinary rows show the first 4,000 characters of a long line and the number omitted. |
| `logs/diagnostics.sqlite3` | `DiagnosticLog` stores errors independently of session journals. Users inspect records through `/diagnostics`, including by error ID. The default model tool registry has no diagnostic lookup tool. |
| `permission-grants.sqlite3` | Saved **Always allow** resource grants (`resource_grants` table keyed by `(project, mode, resource, target)`) |

Saving a user default keeps the loaded project, environment and startup overrides in effect. An explicit selection through `/language`, `/model` or `/effort` also applies to the active session.

SessionStore owns the directory containing `session.jsonl`, `outputs/` and `subagents/`. The catalog skips older flat journals. Resuming reuses the directory and trash moves it as a unit. The digest uses the resolved workspace path with its filesystem spelling. Workspace-scoped lookups (`--continue`, plain REPL `/sessions`, and plain-mode `--resume` without a path) scan only the new slug directory; the fullscreen TUI global session picker (`SessionStore.list_all`) still enumerates legacy slug directories by each journal's recorded `cwd`, and explicit `--resume <FILE>` still opens valid legacy journals.

When a branch write fails, its cursor advances to the retained in-memory entry under the branch lock. The store invokes failure listeners after releasing both the branch and store locks, so a background error can be reported while the foreground is recording an approval. A failed audit append stops `request_permissions` before it publishes the grant.

Main model requests append a `custom/request_header` before adapter dispatch on first use (including resume) and whenever the resolved configuration changes. It records provider, model, API, requested/wire/effective reasoning effort and output limits. Usage remains on the assistant message.

On native Windows, AppContainer session lease journals live separately under `%LOCALAPPDATA%\Virgo\sandbox-sessions\` (overrideable via `VIRGO_WINDOWS_SANDBOX_STATE_DIR`). Normal shutdown and stale-session recovery use the same teardown order. They revoke command and root grants before restoring protected paths, then remove the drive mapping and profile. A cleanup failure leaves the journal available for recovery.

See also: [Execution interface](execution-interface.md) · [Native execution & performance acceptance](execution-acceptance.md) · [Architectural decisions](../decisions/README.md)

## Evaluation telemetry

Comparative live model evaluations use the same model and reasoning effort in both arms, including compaction and fallback calls. Freeze both revisions, fixtures, and acceptance criteria before measuring. Verify the dispatched model and effort at the provider boundary.

Print mode (`-p --format json`) appends a versioned `run_telemetry` record after shutdown. It observes model dispatch attempts at the provider boundary through the unified AI streaming interface, including subagents, retries and compaction, independently of stored conversation history. HTTP attempts enter telemetry when the constructed request reaches the transport's request hook. Each call has an ID, purpose, agent, provider, API, model, effort, duration, stop reason and provider-reported usage (or null fields). Faux calls are synthetic and have no reported tokens. Input counts include cache reads and writes; reasoning is a subset of output when reported. Costs are not inferred. The local tool call count includes rejected calls; the execution count excludes those that did not start. Provider-hosted tools are outside these local counts. An incomplete or missing final record cannot establish complete trial totals. Setup and execution times measure session creation and prompt processing in the CLI, not the entire external trial. The existing session-history usage remains a separate UI estimate.

Every JSON line carries a process-level `run_id`, a sequential `seq`, and monotonic `elapsed_s` measured from initialization of the print UI. Model attempts emit `model_attempt_start` and then either `model_call_start` with `model_call_end` at dispatch and completion, or `model_attempt_end` if dispatch was never reached. A call ID identifies one request, while `model_call_id` and `attempt` link retries of a logical call. Committed prune and summary operations emit separate `compaction` events. Abrupt termination can leave an attempt or request open. Timing intervals use one process's clock.

On a dispatched HTTP request, `model_call_start.output_budget` records the output-limit field and integer value from the final provider request parameters. A request with no output limit has null `field` and `value`. Synthetic calls have a null budget. At completion, `model_call_end` also records `response_received` (whether HTTP response headers arrived) and `http_status` (the received status code, or null). Each entry in `run_telemetry.model_calls` retains the same observations.

VIRGO_EVAL_ARTIFACTS selects the artifact root. Settings, credentials and the diagnostic database stay in VIRGO_HOME. With --no-session, an explicit artifact root retains outputs in runs/<id>/ without a conversation journal. Ordinary memory-only runs discard temporary output on shutdown.

Every saved conversation records HTTP bodies under `responses/<attempt-id>.<response-number>.body`. Evaluation runs with `--no-session` capture bodies under their run directory. Ordinary `--no-session` disables capture. The file contains HTTP content-decoded bytes, including SSE framing. Each chunk is flushed before SDK parsing. A killed process can leave an incomplete event. Bodies may contain sensitive model output and are created with private permissions.

Each attempt writes a `custom/model_attempt_start` to the originating conversation before dispatch. The `attempt_id` identifies its body files and matches the print event ID. Retries share a logical `model_call_id` and use fresh attempt IDs. HTTP responses within one attempt are numbered from one. A `custom/model_attempt_end` reports the observed stop reason. A missing end record leaves the outcome unknown.
