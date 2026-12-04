# 002 — Layered execution boundaries and Broker file tools

[Decisions](README.md) · [Documentation](../README.md) · [简体中文](../../zh-CN/decisions/002-execution-boundaries-and-broker-tools.md)

**Status:** Accepted

## Context

Running every tool—including simple file reads, trusted Python extensions, and MCP servers—inside an OS sandbox adds helper-process startup overhead, complicates approval UX, and creates brittle interactions with user-installed tools. Conversely, allowing arbitrary Shell commands to run without OS-level containment exposes the workspace boundary and ambient credentials.

## Decision

- **Shared execution policy.** `virgo.execution_policy.PermissionPolicy` defines the deny-first rules for Broker file access and native Shell execution in `read-only`, `workspace-edit` and `no-limit` modes.
- **Broker file access.** `read`, `write`, `edit`, `glob`, `grep` and `present_file` use the execution context’s file operations. The Broker checks permissions directly and stages file replacements in the destination directory for atomic `os.replace`. File-only `glob` and directory `grep` can use system `rg` when no read-denied root is inside the search directory. Searches that require per-path policy checks use the in-process Python implementation. The same implementation handles unavailable `rg` and search errors.
- **OS-sandboxed Shell only**: Arbitrary model-spawned commands execute through `SandboxExecutor.run_process(ProcessRequest, context, cancellation)` (`virgo.execution`), compiled into the platform's native sandbox in **Read-Only** and **Workspace-Edit**.
- **Host trusted integrations**: Trusted Python extensions, command hooks, and MCP clients/stdio servers (`HostContext.unrestricted`) run on Host rather than inside the OS sandbox; trust is gated at install or explicit project approval.
- **Immutable per-task context capture**: Each task captures its originating `HostContext` or `SandboxContext` and `ExecutionOrigin` at launch; child subagents and background jobs inherit that snapshot even if the user later changes mode, branch, or UI session.
- **Fail closed, never silently downgrade or replay**: If a native sandbox backend cannot start before payload release, Virgo fails closed (offering an explicit one-shot **No-Limit** choice in interactive Shell sessions without altering session mode). Any failure after payload release (`ExecutionFailed`) never triggers automatic replay. Within a model batch, a permission request runs alone. Its failure prevents all later process calls from starting, including those in subsequent parallel segments. This also protects workspace files when a command would perform local work before reaching the requested resource.

## Tradeoffs and constraints

- **Read overhead.** A single-file Broker `read` opens the approved target directly. Its cost depends on the file being read and requires no repository-wide scan or sandbox startup.
- **Strict execution boundary invariants**: Changes to `virgo.execution` or `virgo.sandbox` must preserve startup acknowledgement, cancellation, process-tree cleanup, and no-replay semantics.
- **Hard denies stay non-grantable**: Private credential paths cannot be overridden through `request_permissions` or saved grants.

## Related

- [Execution interface](../development/execution-interface.md)
- [Permissions & approvals](../guides/permissions.md)
- [Execution boundaries & sandbox](../guides/sandbox.md)
