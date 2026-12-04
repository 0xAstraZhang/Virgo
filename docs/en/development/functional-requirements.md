# Functional requirements catalog

[Documentation](../README.md) · [Acceptance evidence](functional-acceptance.md) · [简体中文](../../zh-CN/development/functional-requirements.md)

## User interaction

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Display conversation progress and results in the selected interactive interface | TUI/REPL rendering, transcript projection and event observation | Stream and terminal results remain associated with the correct run; view changes preserve conversation state |
| Return usable results to a noninteractive caller | Print/text/JSON output adapters | Output uses the requested format; concurrent JSON records are complete and parseable |
| Route commands and ordinary user text to the intended operation | Command parsing and session/runtime facade methods | Valid commands reach their handler; steering/follow-up text is not misclassified; invalid commands preserve the active session |
| Collect explicit decisions through an input adapter with declared capabilities | Declared confirmation/input capabilities and adapter selection (`UI`) | With the same request and answer, supported adapters preserve the approval result; missing confirmation capability prevents interactive escalation |
| Present supported interface text in the selected language | Session-scoped translator and locale resources | Help and approval dialogs use the UI language. Virgo sends its own tool schemas, feedback, and reply-language guidance in English |
| Ask the user for a decision | Synchronous `ask_user(question, options)` in the interactive main conversation | Wait for typed input or a selection from up to three options plus a custom answer. Dismissal, timeout and cancellation record no answer. |

## Model interaction

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Receive normalized streamed text, reasoning, tool calls, and terminal outcomes | Protocol-specific adaptation and stream normalization (`ai/providers/*`) | Equivalent protocol fixtures produce the expected message and stop/error classifications; cancellation stops consumption |
| Use the intended account without borrowing another provider's credentials | Credential lookup, OAuth/API authentication, endpoint binding | Account/endpoint selection uses matching credentials; rejected credentials do not silently select another identity |
| Select an available model and supported reasoning effort | Catalog discovery/cache, model selection and supported-effort mapping (`ModelRegistry`) | The selected model/effort reaches the request; failed selection preserves the active configuration |
| Expose model failures in a form the runtime can handle | Provider error classification and normalized diagnostic metadata | Retryable, overflow, unsupported-capability, fatal, and cancelled outcomes retain their distinct meanings |

## Operations and information acquisition

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Read and locate file content | Numbered `read`, file discovery with `glob`, and `grep` content, file and count modes | Read pages return `line|text` and content matches return `path:line:excerpt`. Directory search can use system `rg`. A nested read-denied root requires the policy-checked Python path. |
| Modify a file | Broker `write` and `edit` with atomic replacement | `write` creates or overwrites. `edit` replaces exact `old_string` with `new_string` (uniquely unless `replace_all=true`), preserving BOM and line endings. Missing, ambiguous, or no-op edits leave the file intact. |
| Run a command and observe its outcome | Selected `bash` or `powershell` with `command`, `workdir`, `timeout` and optional `background` | The foreground call returns the result. A background launch returns job and output IDs. Recognized sandbox failures carry a policy-based hint. |
| Inspect saved output | Session-scoped `OutputStore` and line-based `read_output` | `offset` starts at 1. `limit`, `tail`, `pattern` and `ignore_case` select a bounded page. Ordinary lines show up to 4,000 characters. A pattern can match beyond that prefix. |
| Invoke configured external services and report connection/dispatch outcomes | MCP transport, configuration binding, tool schemas and result projection | Configured services expose valid tools; unavailable services do not stop unrelated startup; results preserve origin and output bounds |
| Search for information using available authorized capabilities | Search capability selection, provider/client planning and rejection-triggered fallback (`extensions/web`, `ai/web.py`, `tools/web.py`) | Search is available or explicitly unavailable; a fallback does not duplicate already-started hosted work; applicable limits are enforced |
| Retrieve a public page | Hosted fetch or client `web_fetch(url)` using DeepSeek or direct HTTP | Client HTTP checks public addresses and redirects and extracts Markdown from HTML. Extracted text over 32 KiB gets an output ID. Fallback respects the call deadline and hosted-work replay guard. |

## Authorization and trust control

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Permit only resources allowed by the effective policy | Deny-first resource policy, effective-mode selection and context binding (`PermissionPolicy`) | Allowed operations succeed; denied file/network operations produce explicit outcomes without widening the mode |
| Constrain model-started arbitrary commands on supported hosts | Native Shell backend and process-launch policy | Native host suites establish the claimed filesystem/network boundary; Broker fixtures do not |
| Obtain and apply resource-specific user authorization | Approval/grant scope, persistence and revision binding | Approval covers the requested operation/resources; refusal, changed arguments, and unrelated tasks cannot reuse it |
| Require explicit authorization for high-risk operations when required by policy | Risk classification, policy-controlled confirmation and one-operation scope (`harness/high_risk.py`, `harness/execution.py`) | Refusal prevents dispatch; accepting one operation does not authorize the next |
| Handle an unavailable native execution boundary without silent escalation or unsafe replay | Startup-state classification and explicit one-shot Host fallback policy (`harness/execution.py`) | Unavailable boundary fails closed unless an eligible one-shot choice is accepted; session mode is unchanged; a possibly started payload is not replayed |
| Keep project-controlled executable configuration within the user's trust choice | Settings filtering, project trust and MCP configuration fingerprints | Untrusted project hooks, MCP servers, providers, extensions, and the `shell`, `search` and `fetch` settings cannot override the corresponding user settings or gain executable authority |

## Task orchestration and control

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Validate and schedule a model’s tool calls | `ai/validate.py` checks the built-in schema subset and coerces declared fields. `agent/loop.py` schedules admitted calls. | Invalid built-in arguments fail before dispatch. Extended external/MCP JSON Schema keywords pass through for the tool to enforce. Concurrent completion preserves submission order in model history. |
| Deliver steering and follow-up input at the appropriate execution boundary | Steering/follow-up queues and delivery precedence (`agent/`) | Queued user input reaches the next permitted boundary without being misclassified or silently dropped |
| Cancel active and queued work according to the runtime cancellation contract | Cancellation propagation, worker interruption and cleanup coordination (`agent/`, `ChildCancellation`) | Cancellation prevents further dispatch and observes the applicable worker/child lifecycle; child abort does not cancel its parent |
| Enforce configured limits on model requests and assistant turns | Shared request-budget scope and atomic consumption, runtime turn-limit enforcement (`RequestBudget`, Agent loop) | Exhausted limits prevent further work; task, auxiliary and child requests share the configured call cap |
| Retry or switch models only under the declared recovery conditions | Failure classification-driven retry count/wait budget, fallback model and core replay guard (`Runtime`) | Retryable failures respect limits; possible hosted execution blocks unsafe automatic replay |
| Continue an independent child conversation | `agent` creates a child or resumes its `agent_id` | Foreground calls return the child’s answer. `background=true` returns a job ID. Children inherit the request budget, cancellation and permission ceiling. A `read_only` child retains its tool restrictions on reuse. |
| Inspect and stop background work | `JobManager`, `job_list`, `job_output`, `job_kill` | Shell and child jobs can be listed, inspected, waited on and cancelled within their originating main conversation. Completion notifications return to that conversation. |
| Maintain the main conversation’s checklist | `todo_write` replaces the entire list with `content` and `status` on each item | Empty lists clear the checklist. Invalid updates preserve the last successful list. Unfinished checklists survive compaction and resume. |

## Conversation and context management

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Recover saved conversation history and branches without silent loss | Locked append-only JSONL branch journal, commit and tail-repair rules (`SessionStore`) | Resume restores the active branch; incomplete-tail repair preserves valid records; authoritative save failure blocks continuation and retains unsaved history |
| Attribute asynchronous work and evidence to the originating conversation | Identity and branch capture at task start, origin propagation and routing (`ExecutionOrigin`, `BranchSource`) | Switching the visible session does not transfer a child's results, permissions, or evidence to another owner |
| Supply the applicable instructions and current tool/context contract to the model | Role-based prompt composition, project-instruction selection and request preparation | Role-specific instructions reach requests; ordinary turns retain append-only prefixes; permission changes update the applicable boundary |
| Keep long conversations usable within the model's context limits | Trigger/target budgets, tail selection, pruning and portable summary strategy (`CompactionController`) | Tool pairs and retained tail remain valid; successful checkpoints survive resume; cancellation/failure does not replace history with an incomplete summary. Fact retention and task quality require separate model evaluations |
| Discover and apply the intended skill instructions | Skill discovery, precedence and explicit invocation | Selected instructions reach the request without reading resources outside the task's allowed scope |

## Observability and diagnostics

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Trace the effective configuration of recorded model requests | Pre-dispatch request headers and auxiliary request metadata (`Runtime`, `harness/telemetry.py`) | Headers and auxiliary records reflect the effective model, protocol, effort and applicable output limit |
| Aggregate provider-reported usage in the intended accounting scope | Per-call usage records, attribution and branch aggregation (`harness/telemetry.py`, `SessionStore`) | Retry/auxiliary/child usage is counted once in the intended scope; this is not billing reconciliation |
| Capture useful failure identity and causes while limiting private data | Capture, redaction, field allowlists and size limits | Error IDs/causes survive; credentials and excluded payloads do not enter projected evidence |
| Retain inspectable diagnostics independently of session persistence | Diagnostic database, deduplication and emergency reporting | Saved records remain queryable; diagnostic write/report failures retain the original failure through the fallback path rather than corrupting session history |
| Inspect recorded errors from the UI | `/diagnostics` reads `DiagnosticLog` by page, cursor or error ID | Users can inspect a failure after session resume. A diagnostic lookup leaves the model context intact. Recording a fault alone does not start another model turn. |

## Extensibility

| Expected behavior | Implementation | Acceptance criteria |
| --- | --- | --- |
| Add configured tools and event behavior with isolated loading failures | Registration ownership, precedence and setup rollback (`ExtensionAPI`) | Failed setup retracts owned registrations; other features and core startup remain usable. This does not assert isolation of every runtime callback |
