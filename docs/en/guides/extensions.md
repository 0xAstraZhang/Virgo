# Virgo extensions

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/guides/extensions.md)

Virgo loads optional Python extensions through `setup(api)` at session startup. The seven bundled extensions are `skills`, `ask_user`, `subagent`, `background`, `web`, `mcp` and `todo`.

## Subagents

Use `agent(description, prompt)` to delegate from the main conversation. Include the task, applicable user constraints and expected result in `prompt`. The child also receives bounded excerpts of user messages from the originating branch, including messages from before compaction.

To select a model for newly created children, set `subagents.model` in your user settings (`~/.virgo/settings.json`). Use a model ID or specify the provider explicitly, for example `{"subagents": {"model": "anthropic/claude-haiku-4-5"}}`. The default, `null`, uses the parent’s model at creation. An existing `agent_id` keeps its model across further runs and session resume. Project settings and startup overrides cannot select the child model.

Set `subagents.effort` to a reasoning level supported by the child model. The default, `null`, uses the parent’s effort when compatible and otherwise uses the child model’s default. An unsupported explicit effort, unavailable model or missing credentials produces an error on delegation.

Only the main agent can create or resume a child. A foreground call waits and returns the answer and a reusable `agent_id`. Pass the same ID with a new prompt to continue an idle child. `/subagents` lists the session’s child conversations, including saved children after resume. With `--no-session`, a child is reusable while the session is open. A child can request `compact_context` when compaction is enabled.

| Task | Tool and result |
| --- | --- |
| Start in the background | Set `background=true` on `agent` or on the selected `bash` or `powershell` tool. A child launch returns `agent_id` and `job_id`. A Shell launch returns `job_id` and a live log `output_id`. |
| List background work | `job_list()` lists shell and child runs owned by the main conversation. The supervisor retains active jobs and its latest 256 finished jobs. |
| Inspect or wait | `job_output(id=…)` returns a snapshot. Pass a single ID for an output preview or child progress. Pass a list for `completed` and `pending` groups. `wait` accepts 0–600 seconds and a positive value waits for any selected job to finish. User input can end a wait early. |
| Stop a run | `job_kill(id=…)` requests cancellation. For a child, the returned `agent_id` identifies the conversation to resume after the run releases it. |

`read_only=true` locks the child to read-only, non-process tools across reuse and session resume. It can use permitted file reads, saved output, read-only MCP tools and web tools. Its tool set excludes Shell, `write`, `edit`, mutating external tools and `request_permissions`. In a sandbox, the parent’s active read or write grants contribute read access only.

After reopening, a run with a recorded start but no terminal status appears as `incomplete`. Inspecting a trace leaves it untouched. Reusing the child repairs any incomplete trailing record before new entries are appended.

If a child fails or is cancelled, the parent receives the stopping reason and recent tool outcomes when available. Successful `write` and `edit` outcomes can include the affected paths.

## Skills

In an interactive session, enter `/skills` to choose an available skill, or `/skills check totals` to send a task with that selection. The menu checks that the selected skill is still available when you confirm. Cancelling leaves the conversation as it was. In print mode, `/skills` lists the available names and descriptions.

To load a skill directly, use `/skill:<name> [task]`. The longest complete skill name matches. For example, when both `Data` and `Data Tools` exist, `/skill:Data Tools check totals` loads `Data Tools`. Project skills under `.agents/skills` or `.virgo/skills` take precedence over a user skill of the same name. The model can read the `SKILL.md` of a project skill listed with a location.

In **Workspace-Edit** and **Read-Only**, private user skills under `VIRGO_HOME` (default `~/.virgo`) are listed with a command for you to run. Running it loads the skill instructions. Relative references still point to the private skill directory, so provide any needed companion files in the workspace. In **No-Limit**, the model receives the user skill's location and can read it using normal file access.

## Questions for the user

In interactive sessions the main agent can call `ask_user(question, options)` and wait for your reply. Without options you type an answer. With up to three choices, the first is marked as recommended and you can always type your own. Dismissing or cancelling the question records no answer. A run woken only by notifications uses `askUser.unattendedTimeout` (default 300 seconds).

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

The five bundled IDs `skills`, `ask_user`, `subagent`, `background` and `web` are reserved. For `mcp`, `todo` and custom IDs, trusted project files take precedence over user files, then bundled implementations. `trustedProjects` is reserved for configuration.

## Handling user input

An `input` handler can return `Handled(message)` to answer directly, or `Handled()` if the operation has no output. In print mode a message becomes the command result. Use `Handled(message, is_error=True)` to reject the input with a reason on stderr and exit code 1.

## Declaring extension tools

Set `side_effect="read"` for a read-only `AgentTool` or `side_effect="write"` for a mutating tool. Supply the model-facing description and parameter schema on `AgentTool`. `spec()` returns the declaration. Use `api.t(...)` to localize UI controls.

Document each tool parameter, including nested fields, the accepted values and the effect of omitting it. Put the outcome and any actionable state, output IDs or continuation instructions in `ToolResult.content`, which reaches the model. Keep presentation-only data in `ToolResult.details`.

Set `ToolResult.is_error` when an extension tool fails, including when it returns JSON. Anthropic receives the flag directly. For OpenAI-compatible APIs, Virgo appends a failure marker to the tool output sent to the model.

`ai/validate.py` validates and coerces the subset used by built-in tools, including required properties, types, bounds, patterns, enumerations and `anyOf`. Integral JSON numbers for integer fields reach callbacks as Python `int` values. Local validation passes extended JSON Schema keywords through to the external tool or MCP server.

String parameters such as paths require string input. Array parameters accept arrays or strings encoding JSON arrays. To accept a single item as a shorthand, declare that input form in the schema or normalize it in the tool’s `prepare_arguments` callback. If a provider sends malformed JSON arguments, the tool stays unstarted. The error reports the decoder’s line and column when available and omits the argument text.

## Todos (`todo`)

`todo_write` replaces the main conversation’s checklist. Each of up to 64 items has `content` (1–2,048 characters, with nonblank text) and a `status` of `pending`, `in_progress` or `completed`. An empty array clears the list.

```json
{
  "todos": [
    {"content": "Inspect the API", "status": "completed"},
    {"content": "Update callers", "status": "in_progress"}
  ]
}
```

A successful call returns `Todos updated.` and stores the full list in the result details on the active branch. Invalid updates leave the last successful list intact. An unfinished checklist can be restored on resume and retained across compaction. Newer calls in the active context take precedence over the retained snapshot.

## Web search and fetch

`web_search` takes a query and an optional result `limit` (1–10, default 5). `web_fetch` takes a public HTTP(S) `url`. The web extension selects hosted capabilities or client tools according to the provider and settings. Use `/search` and `/fetch` to inspect or change the selection. Direct HTTP fetch converts HTML to Markdown. If the extracted text exceeds 32 KiB, the client fetch tool returns a preview and an `output_id`. Use `read_output` to page or search the saved text.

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

Extension and MCP text shares a per-result preview budget of 50 KiB and 2,000 lines. Oversized text blocks can share a saved record or carry individual output IDs. MCP error text is redacted before storage. In the originating session, use `read_output(output_id=…, offset=1, limit=200)` to inspect the first lines. Follow the next line offset, search with `pattern`, or use `tail=true`.

`/mcp` lists configured servers and tool counts. `/mcp reconnect` reloads configuration. With configured servers, `mcp_status` exposes cached connection status and reports tools skipped for invalid schemas.

MCP tools and resource reads can return PNG, JPEG, GIF and WebP images inline up to 5 MiB per decoded image. A resource entry’s `image_index` is its zero-based index in the returned images. Larger images and other binary resources carry `encoding="base64"` and an `output_id` for their encoded data. An attachment storage failure identifies the failed attachment and preserves other available content. A stdio disconnect can include the redacted stderr tail in the error and its diagnostic record.

Within one model reply, tools on the same configured server can overlap when both declare `readOnlyHint: true`. Resource reads and listings also count as reads on the selected server. A write or a tool without an explicit read-only hint waits for earlier calls to that server, and later calls to it wait for the write to return. Calls to different servers can run concurrently.

Servers advertising MCP resources expose `list_mcp_resources`, `list_mcp_resource_templates` and `read_mcp_resource`. Specify the server on each call, pass its opaque nextCursor as cursor for the next page, and read a URI on the same server. Resource-only servers are supported.

If the serialized resource result exceeds the text budget, its preview points to a saved copy of the resource JSON. Use the preview’s ID for line paging or pattern search. An ID inside a resource entry refers to that attachment.

Set `extensions.mcp.deferTools` to `true` to expose `tool_search` when MCP tools are available. Searches by server, name or description add up to five matches to subsequent requests. Each runtime retains its 20 most recently selected tools and tracks selections independently. Reconnecting refreshes the selected tools against the catalog. By default, configured tools are exposed directly.

[Permissions and approvals](permissions.md) · [Architecture](../development/architecture.md) · [Project trust](../decisions/004-untrusted-project-config-isolation.md)
