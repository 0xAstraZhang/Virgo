# Virgo extensions

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/guides/extensions.md)

Virgo loads optional Python extensions through `setup(api)` at session startup. The bundled extensions are `diagnostic_get`, `skills`, `ask_user`, `subagent`, `background`, `web`, `mcp`, and `todo`.

## Subagents

When the parent delegates with `agent`, the `prompt` parameter offers a template organized into Task, Constraints, and Expected result. It asks the parent to restate applicable user constraints, including session-wide restrictions, and allows the Constraints section to be omitted when none apply. Each child also receives bounded, read-only excerpts of the originating branch's user messages. These can include messages from before compaction and the beginning and end of long prompts. The excerpts may omit relevant instructions. Parent assistant turns and tool output stay in the parent conversation.

To select a model for newly created children, set `subagents.model` in your user settings (`~/.virgo/settings.json`). Use a model ID or specify the provider explicitly, for example `{"subagents": {"model": "anthropic/claude-haiku-4-5"}}`. The default, `null`, uses the parent’s model at creation. An existing `agent_id` keeps its model across further runs and session resume. Project settings and startup overrides cannot select the child model.

Set `subagents.effort` to a reasoning level supported by the child model. The default, `null`, uses the parent’s effort when compatible and otherwise uses the child model’s default. An unsupported explicit effort, unavailable model or missing credentials produces an error on delegation.

Only the main agent can create or resume a child, including in the background. Each child can view its own context usage through `session_info`. When compaction is enabled, it can request `compact_context`.

A subagent has an independent conversation identified by `agent_id`. Use `agent` with that ID to continue the conversation with another task. Use `agent_list` to find children in the current session, including after reopening a saved session. With `--no-session`, a child can be reused while its session remains open. Child turns are uncapped. Remove the retired `subagents.maxTurns` and `subagents.maxTotalTurns` settings from older configurations.

| Task | Tool and receipt |
| --- | --- |
| Delegate | `agent(description, prompt)` requires nonblank text for both fields and waits in the foreground. Omit `agent_id` to start a new child. Pass `background=true` to receive a launch receipt and continue other work. The `job_id` identifies this execution. The `agent_id` can be reused once the child is idle. |
| Inspect job status | `job_output(id=[…], wait=N)` observes Shell jobs and child runs until any finishes. It lists `completed` and `pending` IDs, preserves completion notifications and keeps print-mode requirements unchanged. Pass a single ID for the output preview, including when a wait is interrupted. |
| Collect child answers | `agent_wait(job_ids=[…])` returns child answers and claims notifications for children that finish during the wait. Default `all` mode with omitted `timeout` makes the answers required for print-mode completion. An explicit `timeout` or `mode="any"` keeps existing delivery requirements. |
| Send an update | Use `agent_send(agent_id, message)` to send information to a running child. From a child, use `agent_id="parent"`. A queued receipt reports acceptance for delivery. A progress update reaches the lead on its next model turn. |
| Ask and answer | A child sends `kind="question"` to `"parent"`. The parent receives the question and its `message_id`, including during a foreground delegation. Answer with `reply_to=message_id` to let the original execution continue. This implies `kind="reply"`. Omit `reply_to` for updates and new questions. A reply to a question from the parent arrives on the parent’s next regular model turn. A stale question ID produces a delivery error. |
| Find earlier evidence | `history_search` and `history_read` access the caller’s original messages and tool receipts across compaction. The parent can pass the child’s `agent_id`. A child can access its own conversation. |

`agent` returns a JSON run receipt. `agent_wait` accepts a timeout of 0–600 seconds (default 600). Completed answers in the receipt share 50 KiB and supply `output_id` and `next_byte_offset` when shortened. After L1 compaction, the wait receipt’s placeholder points to the first shortened answer. For a group, `history_search` lists all saved answer IDs in job order. `job_list` retains active jobs and the supervisor’s last 256 finished jobs. The `agent_list` status describes a reusable conversation, while job status describes an individual execution.

A positive `wait` in `job_output` or a positive `yield_time` in `job_input` can return early for an open question from a child launched or waited on in the same model response. This includes a background child that asked before `job_input` started. The `wait_ended="needs_reply"` receipt identifies the question. For `job_input`, it also reports the bytes already sent. Use the question's `message_id` to reply and inspect the job before sending further input.

Pass `read_only: true` on `agent` to restrict the child to read-only tools across all permission modes (removing file writes, edits, `file_changes`, shell commands, mutating external/MCP tools, and `request_permissions`, while keeping read-only file, broker, read-only MCP, and web tools consistent with Virgo's Read-Only mode). In a sandbox, the child can read paths covered by the parent’s active read or write grants without another prompt. The `read_only` mode is locked at creation and survives reuse and session resume.

Use `job_kill` with a background child's job ID to interrupt its current run. The receipt includes its `agent_id`. Wait for the run to finish and release the child before resuming its history with `agent`. A terminal receipt reports whether the history is available or another run already holds it. Cancellation and cleanup failures return an error.

After reopening, a run with a recorded start but no terminal status appears as `incomplete`. Inspecting a trace leaves it untouched. Reusing the child repairs any incomplete trailing record before new entries are appended.

When a child fails or is cancelled, the parent receives recent tool outcomes, including up to five completed operations per `file_changes` call and the number omitted. A reported move includes its source and destination. The receipt also retains the stopping reason and reports when side effects are unknown.

If a child publishes the move destination but cannot remove the source, the completed list omits that move. The parent sees the end of the redacted stopping reason (up to 320 UTF-8 bytes), including the instruction to inspect both paths and reconcile their contents before continuing.

## Skills

In an interactive session, enter `/skills` to choose an available skill, or `/skills check totals` to send a task with that selection. The menu checks that the selected skill is still available when you confirm. Cancelling leaves the conversation as it was. In print mode, `/skills` lists the available names and descriptions.

To load a skill directly, use `/skill:<name> [task]`. The longest complete skill name matches. For example, when both `Data` and `Data Tools` exist, `/skill:Data Tools check totals` loads `Data Tools`. Project skills under `.agents/skills` or `.virgo/skills` take precedence over a user skill of the same name. The model can read the `SKILL.md` of a project skill listed with a location.

In **Workspace-Edit** and **Read-Only**, private user skills under `VIRGO_HOME` (default `~/.virgo`) are listed with a command for you to run. Running it loads the skill instructions. Relative references still point to the private skill directory, so provide any needed companion files in the workspace. In **No-Limit**, the model receives the user skill's location and can read it using normal file access.

## Questions for the user

In interactive sessions, `ask_user` accepts `async: true` to display a question and continue independent work. Reply with `/answer <id> <text or option letter>`. Use `/answer` to see the pending question and `/answer cancel <id>` to withdraw it. While a question is pending, another `ask_user` call returns its ID and leaves it open for your reply. Interrupting, switching the conversation, or sending a new message clears it. The lead agent sees `ask_user` only when the interface can accept answers. The tool description explains when to ask for clarification.

## Choose which extensions load

Set `extensions.<id>.enabled` in `~/.virgo/settings.json`. The same switch applies to bundled extensions and custom files. A custom file's ID is its filename without the final `.py`. Extensions default to enabled. For example, this configuration keeps skills available and disables web access tools and the checklist:

```json
{
  "extensions": {
    "skills": { "enabled": true },
    "web": { "enabled": false },
    "todo": { "enabled": false }
  }
}
```

Changes take effect at the next session startup. Disabled implementations are skipped before import. For one session, `--no-extensions` skips all optional extensions, including explicitly enabled ones. Core file tools, Shell, and permission checks remain available.

## Sources and project trust

User extensions live in `~/.virgo/extensions/*.py`. Project extensions live in `.virgo/extensions/*.py`. Project files and project-level `extensions` settings require explicit trust via user-level `extensions.trustedProjects` or `--trust-project-extensions`. This also applies to project MCP configuration, providers, Shell and web routing. See [Execution boundaries and sandbox](sandbox.md).

For `mcp`, `todo`, and custom IDs, a trusted project file takes precedence over a user file, which takes precedence over the bundled implementation. The six other bundled IDs are reserved, as is the configuration key `trustedProjects`. Choose another filename for a custom extension with a reserved name.

## Handling user input

An `input` handler can return `Handled(message)` to answer directly, or `Handled()` if the operation has no output. In print mode a message becomes the command result. Use `Handled(message, is_error=True)` to reject the input with a reason on stderr and exit code 1.

## Upgrading legacy settings and extensions

Move entries from `plugins.<id>` to `extensions.<id>`, including web options such as `searchEnabled`, `fetchEnabled`, and `maxCalls`. Drop any trailing `.py` from names in the old list. Replace each name in `extensions.disabled` with `"enabled": false` under that ID and remove the old list. Remove the old `plugins` and `features` sections, including empty ones. For older `features` files, map `diagnostics` to `extensions.diagnostic_get.enabled` and the search and fetch flags to `extensions.web.searchEnabled` and `extensions.web.fetchEnabled`.

Pass `side_effect="read"` to `AgentTool` for read-only tools and
`side_effect="write"` for mutating tools. The `read_only` constructor argument
has been removed. The `read_only` property is still available when inspecting a
tool.

Supply model-facing descriptions and parameter schemas directly on `AgentTool`. Extensions that used `i18n_key` or `i18n_values` should put the final text in the declaration. Call `spec()` without a translator. Use `api.t(...)` for UI controls previously rendered with `ctx.t(...)`. Third-party tool declarations and returned data keep their source language.

Document each tool parameter, including nested fields, the accepted values and the effect of omitting it. Put the outcome and any actionable state, output IDs or continuation instructions in `ToolResult.content`, which reaches the model. Keep presentation-only data in `ToolResult.details`. If a tool returns no content, Virgo reports whether the tool returned or failed and that it supplied no content.

Set `ToolResult.is_error` when an extension tool fails, including when it returns JSON. Anthropic receives the flag directly. For OpenAI-compatible APIs, Virgo appends a failure marker to the tool output sent to the model.

Tool callbacks receive a Python `int` for integer parameters, including integral JSON values such as `1.0`. Enumeration matching distinguishes booleans from numbers. An optional field that accepts `null` receives `None` when the caller supplies it. Omitting the field leaves the key absent. For an optional, nonnullable declared field, a null placeholder is removed. Extended MCP schemas also normalize numeric strings for declared numbers and validate the result against the full schema.

String parameters such as paths require string input. Array parameters accept arrays or strings encoding JSON arrays. To accept a single item as a shorthand, declare that input form in the schema or normalize it in the tool’s `prepare_arguments` callback. If a provider sends malformed JSON arguments, the tool stays unstarted. The error reports the decoder’s line and column when available and omits the argument text.

## Todos (`todo`)

Enabled by default as a built-in extension. It works directly in **Read-Only**
and **Workspace-Edit**, and exposes `todo_write` to the main model (with no
`/todos` or `/plan` command):

```json
{
  "explanation": "Inspect both sides in parallel before implementing the change.",
  "todos": [
    {"step": "StepA", "content": "Inspect the API", "status": "in_progress"},
    {"step": "StepA", "content": "Inspect callers", "status": "in_progress"},
    {"step": "StepB", "content": "Implement the change", "status": "pending"}
  ]
}
```

Each call replaces the full list of up to 64 items. Each content string and the explanation can contain up to 2,048 characters. `content` and `status` are required; `step` is
optional (for phased ordering: `StepA` through `StepZ`, then `StepAA`, `StepAB`,
and so on), and `explanation` applies to the entire update and is cleared when
omitted or `null`. A shared step permits parallel work; the tool does not enforce
scheduling. An empty list clears the checklist. Multiple items may be
`in_progress`.

On success the model receives `Todos updated.`. Full state stays in result
details and follows the originating conversation and active branch. If compaction
removes the latest complete call/result pair while any item remains unfinished, a
request section retains the entire latest state, including completed items and
the explanation. To keep provider prompt caches warm, that retained section stays
frozen for the rest of the compaction epoch—even if `todo_write` updates or clears
the checklist mid-epoch—and refreshes or clears at the next compaction boundary
(newer `todo_write` calls in the active window supersede it). It survives context
compaction and resume without repeatedly appending snapshots to history. A finished
or cleared list is not pinned across subsequent compactions, and unfinished work
does not force another model turn. Old results without steps remain readable
without inferred grouping.

## MCP (`mcp`)

Enabled by default as a built-in extension using the official
[Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk)
(included in Virgo's dependencies and imported lazily only when at least one
server is configured, so sessions without MCP servers incur zero SDK startup
cost).

Configure servers in `~/.virgo/mcp.json` (or `.virgo/mcp.json` in a trusted
project) using the common format:

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}
    },
    "issues": {
      "url": "https://mcp.example.org/mcp",
      "headers": {"Authorization": "Bearer ${ISSUES_TOKEN}"}
    },
    "legacy": {
      "type": "sse",
      "url": "http://127.0.0.1:8000/sse"
    }
  }
}
```

Choose one endpoint per server.

| Endpoint | Configuration |
| --- | --- |
| stdio | `command` launches a Host process via `SandboxExecutor`. `command`, optional `args`, and `env` support `${VARIABLE}` expansion. Native Windows supports PATH lookup and `.cmd` / `.bat` wrappers such as `npx`. |
| Streamable HTTP | `url` connects from the Host to an absolute HTTP or HTTPS endpoint. Omit the selector or set it to `http` or `streamable-http`. |
| Legacy HTTP+SSE | Set the selector to `sse` and `url` to the server's SSE endpoint. |

Use either `type` or `transport` as the selector. If both appear, they must select the same transport.
URL transports accept an optional `headers` object with string values. Names are case-insensitive and must
be unique. Virgo expands `${VARIABLE}` in header values and reports missing variables before connecting.
MCP errors and diagnostics redact full header values. For `Authorization` and `Proxy-Authorization`,
they also redact the credential following the scheme when it is at least three characters long.
Loopback URLs, including bracketed IPv6, are supported. Fragments and control characters are invalid.
Configure the final endpoint URL directly. Redirected tool calls fail and Virgo never resubmits the call.

Configuration precedence, from lowest to highest, is user `mcp.json`, user `settings.json`,
trusted project `.virgo/mcp.json`, then trusted project `.virgo/settings.json`.
The settings files use the same `mcpServers` key. Project entries require explicit trust via
`extensions.trustedProjects` or `--trust-project-extensions`.
Disabled entries are skipped. Each server has a bounded startup wait and one connection shared by
main and subagent runtimes. Use `callTimeout` to change the default 300-second tool-call timeout
and `includeTools` / `excludeTools` to filter tools by glob. A call timeout cancels that request and reports an unknown remote outcome. Other calls can continue on a healthy connection.

Tools appear as `mcp__<server>__<tool>`. Long or colliding names receive a deterministic hash suffix.
Read-only tools run directly. Mutating tools require approval in **Read-Only** and **Workspace-Edit** and run
directly in **No-Limit**. **Always allow** binds to a SHA-256 fingerprint. For stdio this covers the expanded
command, arguments, and environment overrides. For URLs it covers the canonical transport, the full
configured URL (including the query), and the expanded headers sorted by lowercase name.
Changing any of these inputs requires a new approval.

Extension and MCP text within one tool result shares a preview budget of 51,200 UTF-8 bytes and 2,000 lines, including text from resources and structured results. Oversized text-only results can use one saved record for several blocks. Independently shortened blocks carry their own output IDs. Images remain available in source order. Use `read_output` in the originating session to retrieve the full text by bytes or lines, to search it, or to read its tail.
When several blocks are saved, `history_search` can recover their output IDs
after context compaction or session resume. MCP error text is redacted before it is saved.

`/mcp` is always available to list configured servers and tool counts, and
`/mcp reconnect` reloads `mcp.json` and `settings.json` (a failed reload keeps
the previous connections and tools). `mcp_status` is exposed to the model
dynamically whenever at least one server is configured (hidden otherwise to
save tool schema tokens) and lists tools skipped for invalid input schemas. A missing root `"type": "object"` fails SDK validation of the server's tool list. Check the server error in `/mcp` if none of its tools appear.

MCP tools and resource reads can return PNG, JPEG, GIF and WebP images inline up to 5 MiB per decoded image. Other image formats and larger images retain their MIME type and provide `encoding="base64"` and an `output_id` for the original data, as do other binary resource blobs. Resource descriptors also retain the URI and identify each inline image by its `image_index`. If an attachment write fails, the result identifies the failed attachment and retains the other available content and saved IDs. When a stdio server writes to stderr before disconnecting during a tool or resource request, its redacted stderr tail is available in the error and its diagnostic record.

See also: [Permissions & approvals](permissions.md) · [Architecture](../development/architecture.md) · [ADR 004](../decisions/004-untrusted-project-config-isolation.md)

Within one model reply, tools on the same configured server can overlap when both declare `readOnlyHint: true`. Resource reads and listings also count as reads on the selected server. A write or a tool without an explicit read-only hint waits for earlier calls to that server, and later calls to it wait for the write to return. Calls to different servers can run concurrently.

Servers advertising MCP resources expose `list_mcp_resources`, `list_mcp_resource_templates` and `read_mcp_resource`. Specify the server on each call, pass its opaque nextCursor as cursor for the next page, and read a URI on the same server. Resource-only servers are supported.

An oversized `read_mcp_resource` reply returns a JSON preview with `truncated=true`. Compare `shown_count` with `total_count` for the number of entries displayed and returned. A shortened text entry has `text_truncated=true`. Read the complete resource JSON, including any omitted metadata, with the top-level `output_id` and `read_output` starting at `byte_offset=0`. Within an entry, `output_id` identifies its base64 data and `image_index` identifies an image attachment by its zero-based position. Text-only models receive `images_omitted=true` when the resource contains image attachments.

Set `extensions.mcp.deferTools` to `true` to expose `tool_search` in sessions with MCP tools. Each search by server, name or description adds up to five matches to subsequent model requests. Keywords match substrings and words in identifiers, so `listReports`, `ListReports` and `list_reports` can find the same operation. Each runtime retains its 20 most recently selected tools, and a page gives the total and a continuation offset when more matches exist. A search with no matches keeps earlier selections. When a server reconnects or finishes starting, selected tools still in the catalog use their latest schemas, and removed tools drop out. The main agent and each subagent track their own selections for the lifetime of their runtime. A newly selected tool can first be called in the next model reply from that runtime. MCP calls still follow the usual permission and config-fingerprint approval rules. The default exposes all configured tools directly.
