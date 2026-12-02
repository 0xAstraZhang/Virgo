# Execution interface

[Documentation](../README.md) · [Project home](../../../README.md) · [简体中文](../../zh-CN/development/execution-interface.md)

Execution is core infrastructure layered across `virgo._win32`, `virgo.execution_policy`, `virgo.execution_types`, `virgo.process`, the mutually independent leaves (`virgo.file_access`, `virgo.output_store`, `virgo.sandbox`), and the composition facade `virgo.execution`. The session selects **Read-Only**, **Workspace-Edit**, or **No-Limit** (`execution.mode`) and captures the originating task's immutable execution context (`HostContext` or `SandboxContext`). Child and deferred tasks retain that context instead of reading the active UI session.

The Windows backend uses pywin32 for operating-system resource queries and handle lifetime. Virgo owns the grant and cleanup rules and preserves raw ACL entries when installing an inherited DACL.

Set `interactive: true` on a background or yielded Shell call to open a UTF-8 input pipe. `job_input` writes `chars` verbatim. Include `\n` when the receiving program expects a line, or set `close_stdin: true` to send EOF after the write. The tool checks the originating task, current execution permissions, and the submitted characters, including destructive statements sent to a database client. A full pipe, failed write or partial write returns an error immediately. A partial write reports the number of bytes accepted and leaves the pipe open. The pipe supports programs that accept redirected stdin. Full-screen programs that require a controlling terminal need a PTY.

Foreground and background Shell calls accept `workdir`. Relative directories resolve against the task directory for that call. Command review and launch use the resolved directory under the original workspace permissions. An unavailable directory prevents startup.

Shell accepts `yield_time` in seconds (0–60) when background jobs are available. If the process finishes during the launch wait, the receipt delivers completion and exit status. Otherwise the same job continues and delivers one completion notification. `job_input` accepts the same wait after a successful write (default 0). Queued user input or cancellation ends the input wait early and leaves the process running. `timeout` controls the process lifetime independently.

Both receipts return the next page of output from the same job. `output_id` identifies the full log, `output_bytes` counts all bytes captured at the snapshot, and the half-open byte range `[output_start, output_end)` identifies the bytes shown. Each page contains up to 8 KiB. When `truncated` is true, continue with `read_output(output_id, offset=output_end)` or the next interaction. A partial UTF-8 character at a live log's end stays pending until its remaining bytes arrive. `job_output` inspects the tail independently.

## Policy and process launch

- `virgo.execution_policy.PermissionPolicy` is the single deny-first policy data model shared by Broker file tools and native Shell sandboxes. Core policy definitions (`ExecutionMode`, `DEFAULT_MODES`, `HOST_MODE`, `PermissionSnapshot`, `PROTECTED_NAMES = (".virgo",)`, `PRIVATE_HOME_RELATIVES`, `default_private_paths`, `default_deny_rules`, `filter_sandbox_environment`) remain a pure leaf with no imports from `virgo.sandbox`, `virgo.execution`, or `virgo.harness`. Platform mode probing (`is_windows_sandbox_supported()`, `default_execution_mode()`) and `HostContext` / `SandboxContext` / `SandboxExecutor` composition live in `virgo.execution`. Hard `read`-denies on private credential paths are unoverridable (`hard_denied`), while confirmable `write`-denies on project `.virgo` can be overridden by explicit user grants (`policy.grant(...)`).
- `virgo.execution_types` defines the shared execution contracts (`ExecutionContext`, `ProcessRequest`, `ProcessHandle`, `ExecutionUnavailable`, `ExecutionFailed`, `ExecutionCancelled`, `FileAccessDenied`, and environment helpers), and `virgo.process` provides POSIX `HostProcess` and Windows `WindowsProcess` supervision without cyclic imports into `virgo.execution` or `virgo.tools`.
- `SandboxExecutor.run_process(request, context, cancellation)` is the single local process entry point. `ProcessRequest` specifies explicit `argv`, `cwd`, base `env`, optional validated `env_overrides`, and stdio streams. Unrestricted contexts (including No-Limit Shell and Host stdio MCP servers via `HostContext.unrestricted`) run directly on Host without probing native sandbox backends.
- Native Shell adapters compile `PermissionPolicy` into platform backends:
  - **Linux (`bubblewrap`)**: `--ro-bind / /` wide read-only host view, masked `private_paths`, dropped capabilities, `--info-fd` startup acknowledgement, and no `libseccomp` dependency. The launcher must return a complete JSON object with a positive integer child PID. A truncated or invalid receipt, or an empty pipe without a confirmed wrapper rejection, reports unknown execution with possible effects and suppresses replay.
  - **macOS (Seatbelt)**: direct `/usr/bin/sandbox-exec` (probed once per executor) + `HostProcess` process-group supervision.
  - **Native Windows (Standard AppContainer `windows-appcontainer`)**: NTFS and ReFS Dev Drive support, session-level single SID + single-call OS-propagated `SetNamedSecurityInfoW` inheritable ACEs, automatic read-only ACEs for `.venv` base Python and user-owned `PATH` toolchains, `protect_readonly_path()` on unapproved `.virgo`, session-local `DefineDosDeviceW` virtual drive when ancestors lack `S-1-15-2-1`, write-ahead JSON crash-recovery journal, and direct `CreateProcessW` + `WindowsProcess` kill-on-close Job Object supervision.
- Startup acknowledgement, cancellation, process-tree cleanup, and no-replay diagnostics are owned by those implementations. An unavailable native boundary never silently falls back to Host (interactive Shell sessions may ask the user for an explicit one-shot No-Limit fallback before payload start). Any failure after payload release (`ExecutionFailed`) never triggers automatic replay.

## Broker file tools, OutputStore, and Host MCP

- **File tools** (`virgo.tools.fs` + `virgo.file_access`) enforce `PermissionPolicy` directly inside the Broker. When reading a directory entry, the Broker can open it with `O_NOFOLLOW` under a checked parent. If the entry is a symlink or the flag is unavailable, the Broker resolves the target and checks its read permission before opening it. Writes use atomic temp-file replacement (see [ADR 002](../decisions/002-execution-boundaries-and-broker-tools.md)).
  - Within one model tool batch, Broker file calls targeting the same path or overlapping directory trees run in submission order if either call writes. In No-Limit mode, a `write` or `edit` through a file symlink orders calls against both the link entry and its resolved destination. Restricted modes reject writes through a final symlink. Independent paths and read-only batches can run concurrently.
  - `read` streams text pages with 1-based line numbers (`<line>|`). A partial page gives the next offset. Its total line count is available only when the scan reaches EOF. Byte pages preserve complete UTF-8 characters. If the first character exceeds `byte_limit`, the page includes that character and advances `next_byte_offset` past it when more data remains.
  - `file_changes` applies an ordered list of regular-file edits, creations, moves and deletions. The Broker checks all declared paths before writing. A move requires read and write access to its source and write access to its destination. Create and move publish an unused destination using a filesystem hard link. Moving requires both paths on the same filesystem; if unlinking the source fails the receipt identifies both names. A failed later operation reports the completed prefix, which remains applied. Batches containing this tool run sequentially.
  - `edit` requires `old_text` and `new_text` for every replacement. An explicit empty `new_text` deletes the match. Edits preserve bytes outside the matched spans. New lines use the first affected line's terminator, or the preceding terminator on an unterminated final line.
  - `glob` and `grep` respect `.gitignore` by default through the policy-checked Python matcher (`include_ignored=true` includes ignored files). Both flag incomplete directory searches when more than 100,000 eligible files are encountered. All three `grep` modes (`content`, `files`, `count`) match Unicode text one line at a time by default. `multiline=true` searches across lines and `fixed_strings=true` treats the pattern literally. Directory searches report oversized files (over 5 MiB) and read failures.
- **Command outputs** (`virgo.output_store.OutputStore`) are piped to the Broker and persisted per session under `<session-dir>/outputs` using compact 16-char IDs (`out_<12-hex>`, backward-compatible with legacy 48-hex IDs), supporting pattern search, tail reads, line paging, and UTF-8 boundary-aligned byte pagination (`read_output`), and session-trash cleanup. Short foreground output stays in memory. When capturing or closing a foreground spill fails, the shell reports the capture failure after process cleanup and discards the incomplete record.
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
