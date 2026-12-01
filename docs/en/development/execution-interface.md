# Execution interface

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/development/execution-interface.md)

Execution is core infrastructure layered across `virgo._win32`, `virgo.execution_policy`, `virgo.execution_types`, `virgo.process`, the mutually independent leaves (`virgo.file_access`, `virgo.output_store`, `virgo.sandbox`), and the composition facade `virgo.execution`. The session selects **Read-Only**, **Workspace-Edit**, or **No-Limit** (`execution.mode`) and captures the originating task's immutable execution context (`HostContext` or `SandboxContext`). Child and deferred tasks retain that context instead of reading the active UI session.

The Windows backend uses pywin32 for operating-system resource queries and handle lifetime. Virgo owns the grant and cleanup rules and preserves raw ACL entries when installing an inherited DACL.

Background Shell calls can set `interactive: true` to opt into UTF-8 line input through a pipe. `job_input(id, line)` checks the originating task and execution context, compares current effective grants with the launch permissions, applies Shell high-risk checks to the line including destructive statements sent to a database client, and appends a newline. Use `job_output` to inspect replies. Full-screen and controlling-terminal programs require a PTY and are unsupported.

Foreground and background Shell calls accept `workdir`. Relative directories resolve against the task directory for that call. Command review and launch use the resolved directory under the original workspace permissions. An unavailable directory prevents startup.

When background jobs are available, Shell accepts `yield_time` in seconds (0–60). A command that finishes within that wait returns its completion and exit status directly. Otherwise it returns a job ID and delivers completion asynchronously. `timeout` sets the process lifetime independently. The same process runs throughout.

## Policy and process launch

- `virgo.execution_policy.PermissionPolicy` is the single deny-first policy data model shared by Broker file tools and native Shell sandboxes. Core policy definitions (`ExecutionMode`, `DEFAULT_MODES`, `HOST_MODE`, `PermissionSnapshot`, `PROTECTED_NAMES = (".virgo",)`, `PRIVATE_HOME_RELATIVES`, `default_private_paths`, `default_deny_rules`, `filter_sandbox_environment`) remain a pure leaf with no imports from `virgo.sandbox`, `virgo.execution`, or `virgo.harness`. Platform mode probing (`is_windows_sandbox_supported()`, `default_execution_mode()`) and `HostContext` / `SandboxContext` / `SandboxExecutor` composition live in `virgo.execution`. Hard `read`-denies on private credential paths are unoverridable (`hard_denied`), while confirmable `write`-denies on project `.virgo` can be overridden by explicit user grants (`policy.grant(...)`).
- `virgo.execution_types` defines the shared execution contracts (`ExecutionContext`, `ProcessRequest`, `ProcessHandle`, `ExecutionUnavailable`, `ExecutionFailed`, `ExecutionCancelled`, `FileAccessDenied`, and environment helpers), and `virgo.process` provides POSIX `HostProcess` and Windows `WindowsProcess` supervision without cyclic imports into `virgo.execution` or `virgo.tools`.
- `SandboxExecutor.run_process(request, context, cancellation)` is the single local process entry point. `ProcessRequest` specifies explicit `argv`, `cwd`, base `env`, optional validated `env_overrides`, and stdio streams. Unrestricted contexts (including No-Limit Shell and Host stdio MCP servers via `HostContext.unrestricted`) run directly on Host without probing native sandbox backends.
- Native Shell adapters compile `PermissionPolicy` into platform backends:
  - **Linux (`bubblewrap`)**: `--ro-bind / /` wide read-only host view, masked `private_paths`, dropped capabilities, `--info-fd` startup acknowledgement, and no `libseccomp` dependency.
  - **macOS (Seatbelt)**: direct `/usr/bin/sandbox-exec` (probed once per executor) + `HostProcess` process-group supervision.
  - **Native Windows (Standard AppContainer `windows-appcontainer`)**: NTFS and ReFS Dev Drive support, session-level single SID + single-call OS-propagated `SetNamedSecurityInfoW` inheritable ACEs, automatic read-only ACEs for `.venv` base Python and user-owned `PATH` toolchains, `protect_readonly_path()` on unapproved `.virgo`, session-local `DefineDosDeviceW` virtual drive when ancestors lack `S-1-15-2-1`, write-ahead JSON crash-recovery journal, and direct `CreateProcessW` + `WindowsProcess` kill-on-close Job Object supervision.
- Startup acknowledgement, cancellation, process-tree cleanup, and no-replay diagnostics are owned by those implementations. An unavailable native boundary never silently falls back to Host (interactive Shell sessions may ask the user for an explicit one-shot No-Limit fallback before payload start). Any failure after payload release (`ExecutionFailed`) never triggers automatic replay.

## Broker file tools, OutputStore, and Host MCP

- **File tools** (`virgo.tools.fs` + `virgo.file_access`) enforce `PermissionPolicy` directly inside the Broker. When reading a directory entry, the Broker can open it with `O_NOFOLLOW` under a checked parent. If the entry is a symlink or the flag is unavailable, the Broker resolves the target and checks its read permission before opening it. Writes use atomic temp-file replacement (see [ADR 002](../decisions/002-execution-boundaries-and-broker-tools.md)).
  - Within one model tool batch, Broker file calls targeting the same resolved path run in submission order if any of them writes. Independent paths and read-only batches can run concurrently.
  - `read` streams text pages with 1-based line numbers (`<line>|`). A partial page gives the next offset. Its total line count is available only when the scan reaches EOF. Byte pages preserve complete UTF-8 characters. If the first character exceeds `byte_limit`, the page includes that character and advances `next_byte_offset` past it when more data remains.
  - `file_changes` applies an ordered list of regular-file edits, creations, moves and deletions. The Broker checks all declared paths before writing. A move requires read and write access to its source and write access to its destination. Create and move publish an unused destination using a filesystem hard link. Moving requires both paths on the same filesystem; if unlinking the source fails the receipt identifies both names. A failed later operation reports the completed prefix, which remains applied. Batches containing this tool run sequentially.
  - `edit` requires `old_text` and `new_text` for every replacement. An explicit empty `new_text` deletes the match. Edits preserve bytes outside the matched spans. New lines use the first affected line's terminator, or the preceding terminator on an unterminated final line.
  - `glob` and `grep` respect `.gitignore` by default through the policy-checked Python matcher (`include_ignored=true` includes ignored files). Both flag incomplete directory searches when more than 100,000 eligible files are encountered. All three `grep` modes (`content`, `files`, `count`) match Unicode text one line at a time by default. `multiline=true` searches across lines and `fixed_strings=true` treats the pattern literally. Directory searches report oversized files (over 5 MiB) and read failures.
- **Command outputs** (`virgo.output_store.OutputStore`) are piped to the Broker and persisted per session under `<session-dir>/outputs` using compact 16-char IDs (`out_<12-hex>`, backward-compatible with legacy 48-hex IDs), supporting pattern search, tail reads, line paging, and UTF-8 boundary-aligned byte pagination (`read_output`), and session-trash cleanup. Untruncated foreground commands unlink their temporary spool immediately.
- **MCP servers** share one connection across main and subagent runtimes. Virgo starts stdio servers via `HostContext.unrestricted` and `SandboxExecutor`; for URL transports, the Host client connects to the configured endpoint. Both enforce project trust and fingerprint-bound tool approvals (see [MCP configuration](../guides/extensions.md#mcp-mcp)).
- Each POSIX Host command owns a process group (`HostProcess`); Windows Host commands run inside a kill-on-close Job Object (`WindowsProcess`).

## Reading captured output

A truncated client-side `web_fetch` result includes an `output_id` and the UTF-8 byte offset immediately after its preview. Pass that `next_offset` as the `offset` of `read_output` to continue.

Foreground shell calls take an optional `preview_kib` (1–50 KiB). A shortened preview includes an `output_id` for the full capture. On the same ID, any of these `read_output` arguments can be used:

| Evidence wanted | Arguments in addition to `output_id` |
|---|---|
| A matching line and its neighbors | `pattern="ERROR", fixed_strings=true, context=2` |
| A window of numbered lines | `line_offset=30, line_limit=10` |
| The last ten lines | `tail=true, line_limit=10` |
| A byte range | `offset=0, limit=4096` |

A partial byte page starts with a header giving the zero-based range `[offset, end_offset)`, total bytes and `next_offset`. Pass the returned cursor as the next `offset` to account for UTF-8 alignment. For example, reading four bytes of `AB界CD` yields `AB` and `next_offset=2`. A null cursor marks the end. A complete output read from the beginning contains only the body.

File and saved-output searches show an excerpt around the first match on a long line. In file grep, `limit` counts matching lines in content mode and matching files in files/count mode (default 100). A missing search target returns an error. An ambiguous edit lists the first five candidate start lines at most. File edits report the original line range when punctuation or whitespace normalization was needed.

Saved-output pattern search pauses at a line longer than 1 MiB. The result identifies the unsearched byte range for byte paging and gives the next line offset when more lines follow.

See also: [Architecture overview](architecture.md) · [Permissions & approvals](../guides/permissions.md) · [Execution acceptance](execution-acceptance.md) · [ADR 002](../decisions/002-execution-boundaries-and-broker-tools.md)
