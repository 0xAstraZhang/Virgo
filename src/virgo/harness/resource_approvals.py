"""Resource-scoped session and persistent approvals for managed and external tools."""
from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path

from .. import execution_policy
from ..agent import Block, ToolResult
from ..ai.validate import validate
from ..execution import FileAccessDenied, SandboxContext, SandboxExecutor
from ..execution_policy import (
    PathRule,
    PermissionSnapshot,
    default_deny_rules,
    default_private_paths,
    default_user_readable_paths,
)
from ..file_access import resolve_read_path, resolve_write_path
from ..i18n import english
from ..tools.shell import ShellTool
from .origin_context import source_for
from .resource_rules import ResourceRules, external_tool_target


class HostExecutionProvider:
    name = "host"

    def __init__(self, session):
        self.session = session

    def for_context(self, context):
        runtime = self.session.runtime_for_context(context)
        if runtime is None:
            raise ValueError("Execution requires the originating runtime context")
        return runtime.execution_context

    def filter_tools(self, runtime, tools):
        return tools

    def _confirmation_blocker(self, base, signal, caller) -> str | None:
        snapshot = getattr(base, "permission_snapshot", None)
        if self.session.approval_policy == "never" or (snapshot and snapshot.approval == "never"):
            return "approval_disabled"
        if signal is not None and signal.is_set():
            return "cancelled"
        if caller is None:
            return "confirmation_unavailable"
        return None

    def _confirmation_expiry(self, runtime, base, signal, revision) -> str | None:
        if signal is not None and signal.is_set():
            return "cancelled"
        if (base is not runtime.execution_context or self.revision != revision
                or self.session.approval_policy == "never"):
            return "cancelled_or_expired"
        return None


def manage_grants(session, command):
    rules = ResourceRules(session.paths.private)
    project = str(session.main.execution_context.workspace)
    if command == "grants":
        rows = rules.list(project)
        session.ui.command_result("\n".join(
            f"{identifier}  {mode}  {resource}={target}"
            for identifier, mode, resource, target in rows
        ) or "No saved grants for this project.")
        return
    _, _, identifier = command.partition(" ")
    if not identifier.isascii() or not identifier.isdecimal():
        raise ValueError("Use /permissions revoke ID with an ID from /permissions grants")
    if not rules.revoke(project, int(identifier)):
        raise ValueError("Unknown permission grant for this project")
    session.ui.command_result(f"Revoked grant {identifier}.")


def _extend(base, grants):
    if not grants:
        return base
    rules = []
    for kind, target in grants:
        if kind == "read_paths":
            rules.append(PathRule(Path(target), "read", "allow"))
        elif kind == "write_paths":
            rules.append(PathRule(Path(target), "write", "allow"))
    if not rules:
        return base
    policy = base.policy.grant(*rules)
    return replace(base, resources=replace(base.resources, policy=policy))


def _as_block(result):
    if result is not None and result.is_error:
        return Block(result.as_text(), result.details)
    return None


class ResourceApprovals:
    def _origin_mode_key(self, context, base) -> tuple[str, str] | None:
        snapshot = getattr(base, "permission_snapshot", None)
        if snapshot is None:
            return None
        source = source_for(self.session, context)
        if source is None:
            return None
        return (source.identity, snapshot.grant_mode_id)

    def _effective_grants(self, context, base) -> tuple[tuple[str, str], ...]:
        snapshot = getattr(base, "permission_snapshot", None)
        if (snapshot is None or snapshot.approval == "never"
                or self.session.approval_policy == "never"):
            return ()
        project = str(base.workspace)
        rules = ResourceRules(self.session.paths.private)
        saved = rules.match(project, snapshot.grant_mode_id)
        om_key = self._origin_mode_key(context, base)
        with self.session.state_lock:
            session_items = list(self._session_grants.get(om_key, ())) if om_key is not None else []
        grants = [*saved, *session_items]
        if snapshot.read_only_grants_from is not None:
            # Writable paths imply read access. A delegated reader inherits only that part.
            grants = [("read_paths", target) for kind, target in grants if kind in {"read_paths", "write_paths"}]
        return tuple(dict.fromkeys(grants))

    def for_context(self, context):
        base = super().for_context(context)
        if getattr(base, "provider", None) == "host":
            return base
        grants = self._effective_grants(context, base)
        if not grants:
            return base
        key = (id(base), grants)
        with self.session.state_lock:
            cached = self._context_cache.get(key)
            if cached is not None and cached[0] is base:
                return cached[1]
            extended = _extend(base, grants)
            if len(self._context_cache) >= 32:
                self._context_cache.clear()
            self._context_cache[key] = (base, extended)
            return extended

    def _denial(self, policy, message, dimension=None, target=None, *, escalatable=False, reason=None):
        return ToolResult.error(str(message), details={"status": "resource_denied", "boundary": {
            **(policy.describe() if policy is not None else {}), "kind": "resource_denied", "dimension": dimension,
            "target": str(target) if target else None,
            "payload_started": False, "side_effects": "none", "escalation_available": escalatable,
            **({"reason": reason} if reason else {}),
        }})

    def _approval_error(self, base, reason, resources=(), *, detail=None):
        dimension, target = resources[0] if len(resources) == 1 else (None, None)
        key = reason
        if dimension == "external_tool":
            dimension, target = "unmanaged_tool", target.rpartition(":")[0]
            if reason == "user_declined":
                key = "external_declined"
        message = english(f"features.permission.{key}")
        return self._denial(base, f"{detail} {message}" if detail else message, dimension, target, reason=reason)

    def _check(self, event, policy):
        scope = event.tool.execution_scope if event.tool else "external"
        if scope == "external":
            if event.tool is not None and event.tool.read_only:
                return None
            return self._denial(policy, "This external operation can modify host state; approve this tool.",
                                "unmanaged_tool", event.tool_name, escalatable=True)
        if scope == "file":
            try:
                path = event.args.get("path", ".")
                if not isinstance(path, str):
                    raise ValueError("File operations require a path")
                if event.tool.read_only:
                    policy.check_read(resolve_read_path(path, event.cwd))
                else:
                    policy.check_write(resolve_write_path(path, event.cwd))
            except FileAccessDenied as error:
                if error.dimension == "protected_path":
                    return self._denial(policy, error, error.dimension, error.target, reason="protected_path")
                result = self._denial(policy, str(error), error.dimension, str(error.target), escalatable=True)
                result.details["boundary"]["missing_resources"] = [(error.dimension, str(error.target))]
                return result
            except (KeyError, TypeError, ValueError, OSError) as error:
                return ToolResult.error(str(error), details={"status": "file_error", "boundary": {
                    **policy.describe(), "dimension": "filesystem", "payload_started": False, "side_effects": "none",
                }})
        if scope == "process" and isinstance(event.tool, ShellTool) and "workdir" in event.args:
            cwd = Path(event.cwd).resolve()
            if policy.private_path(cwd):
                return self._denial(policy, f"Working directory is inside private Virgo storage: {cwd}",
                                    "protected_path", cwd, reason="protected_path")
            try:
                policy.check_read(cwd)
            except FileAccessDenied as error:
                if error.dimension == "protected_path":
                    return self._denial(policy, error, error.dimension, error.target, reason="protected_path")
                result = self._denial(policy, error, error.dimension, error.target, escalatable=True)
                result.details["boundary"]["missing_resources"] = [(error.dimension, str(error.target))]
                return result
        return None

    def _external_write(self, event) -> bool:
        return bool(event.tool is not None and event.tool.execution_scope == "external"
                    and not event.tool.read_only)

    def _record_session_grants(self, context, base, resources) -> None:
        om_key = self._origin_mode_key(context, base)
        if om_key is None:
            return
        bucket = self._session_grants.setdefault(om_key, [])
        for item in resources:
            if item not in bucket:
                bucket.append(item)

    def _run_denied(self, context, resources) -> bool:
        runtime = self.session.runtime_for_context(context)
        run_id = getattr(runtime, "run_id", None) if runtime is not None else None
        if not run_id:
            return False
        with self.session.state_lock:
            denied = self._run_denials.get(run_id)
            if not denied:
                return False
            for kind, target in resources:
                if (kind, target) in denied:
                    return True
                if kind in {"read_paths", "write_paths"}:
                    grant = PathRule(Path(target), "read" if kind == "read_paths" else "write")
                    if any(grant.covers(Path(path), "read" if denied_kind == "read_paths" else "write")
                           for denied_kind, path in denied if denied_kind in {"read_paths", "write_paths"}):
                        return True
            return False

    def _record_run_denials(self, runtime, resources) -> None:
        run_id = getattr(runtime, "run_id", None) if runtime is not None else None
        if not run_id:
            return
        if len(self._run_denials) >= 32 and run_id not in self._run_denials:
            self._run_denials.pop(next(iter(self._run_denials)), None)
        self._run_denials.setdefault(run_id, set()).update(resources)

    def _confirm_external(self, event, base, resources):
        question = self.session.t("ui.approval.external", tool=event.tool_name,
                                  arguments=json.dumps(event.args, ensure_ascii=False))
        return self._ask(event, base, resources, question, persistent=bool(external_tool_target(event)))

    def _admit(self, event, *, consume):
        base = super().for_context(event)
        external = self._external_write(event)
        policy = base if external else self.for_context(event)
        block = self._check(event, policy)
        process = bool(event.tool and event.tool.execution_scope == "process")
        if not block:
            if consume and policy is not base and process:
                policy.validate_native(event.cwd)
            return None

        boundary = block.details["boundary"]
        dimension = boundary["dimension"]
        if external:
            target = external_tool_target(event) or f"{event.tool_name}:session"
            missing = (("external_tool", target),)
            if missing[0] in self._effective_grants(event, base):
                return None
        elif dimension in {"read_paths", "write_paths"}:
            missing = tuple(boundary.get("missing_resources") or ((dimension, boundary["target"]),))
        else:
            return block
        caller = self.session.ui.confirmation_handler()
        blocker = self._confirmation_blocker(base, event.signal, caller)
        if blocker or event.signal is None:
            return self._approval_error(policy, blocker or "confirmation_unavailable", missing,
                                        detail=None if external else block.as_text())
        if self._run_denied(event, missing):
            return self._approval_error(base, "already_denied_this_turn", missing)
        if not consume:
            # Hooks may still inspect or rewrite arguments; prompt immediately before execution.
            return None
        if external:
            return self._confirm_external(event, base, missing)
        _, errors = validate(copy.deepcopy(event.args), event.tool.parameters)
        if errors:
            return self._denial(base, "; ".join(errors), dimension, boundary["target"])
        return self._confirm(event, base, missing, block.as_text())

    def preflight(self, event):
        return _as_block(self._admit(event, consume=False))

    def before_execute(self, event):
        return _as_block(self._admit(event, consume=True))

    def revoke(self):
        with self.session.state_lock:
            self.revision += 1
            self._session_grants.clear()
            self._run_denials.clear()
            self._context_cache.clear()

    def _confirm(self, context_or_event, base, missing, reason):
        cwd = Path(getattr(context_or_event, "cwd", base.workspace)).resolve()
        project = Path(base.workspace).resolve()
        display_tool = getattr(context_or_event, "tool_name", "permission")
        display_args = getattr(context_or_event, "args", {})
        lines = []
        for kind, target in missing:
            if kind in {"read_paths", "write_paths"}:
                lines.append(self.session.t(f"features.permission.{kind}", path=target))
            else:
                lines.append(json.dumps((kind, target), ensure_ascii=False))
        operation = display_tool
        if display_args:
            operation += " " + json.dumps(display_args, ensure_ascii=False)
        lines.extend([self.session.t("ui.approval.operation", operation=operation),
                      self.session.t("ui.approval.reason", reason=reason),
                      self.session.t("ui.approval.cwd", cwd=cwd)])
        if project != cwd:
            lines.append(self.session.t("ui.approval.project", project=project))
        return self._ask(context_or_event, base, missing, "\n".join(lines), audit_tool=display_tool)

    def _ask(self, context, base, missing, question, *, persistent=True, audit_tool=None):
        runtime = self.session.runtime_for_context(context)
        signal = context.signal
        caller = self.session.ui.confirmation_handler(prefer_persistent=persistent)
        with self.session.state_lock:
            if runtime is None or signal is None or base is not runtime.execution_context:
                return self._approval_error(base, "cancelled_or_expired", missing)
            if blocker := self._confirmation_blocker(base, signal, caller):
                return self._approval_error(base, blocker, missing)
            rev_before = self.revision
        answer = caller(question, context.agent)
        with self.session.state_lock:
            if expired := self._confirmation_expiry(runtime, base, signal, rev_before):
                return self._approval_error(base, expired, missing)
            if audit_tool is not None:
                runtime.origin.root.append("custom", kind="permission_request", data={
                    "tool": audit_tool,
                    "permissions": missing,
                    "approved": answer in {"y", "a"},
                    "scope": "persistent" if answer == "a" else "session",
                })
            if answer == "n":
                self._record_run_denials(runtime, missing)
                return self._approval_error(base, "user_declined", missing)
            if answer not in {"y", "a"}:
                return self._approval_error(base, "confirmation_unavailable", missing)
            if answer == "a" and persistent:
                ResourceRules(self.session.paths.private).allow(
                    str(base.workspace), base.permission_snapshot.grant_mode_id, missing,
                )
            self._record_session_grants(context, base, missing)
        scope = "Saved for this project and active in this session." if answer == "a" and persistent else "Approved for this session."
        grants = [{"resource": kind, "target": target} for kind, target in missing]
        return ToolResult.text(scope + " " + json.dumps(grants, ensure_ascii=False), {"grants": grants})


class SandboxExecutionProvider(ResourceApprovals, HostExecutionProvider):
    name = "sandbox"

    def __init__(self, session, executor=None):
        super().__init__(session)
        self.executor = executor or SandboxExecutor()
        self.revision = 0
        self._session_grants: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self._run_denials: dict[str, set[tuple[str, str]]] = {}
        self._context_cache: dict[tuple[int, tuple[tuple[str, str], ...]], tuple[object, object]] = {}

    def context_for_mode(self, runtime, mode, revision):
        if execution_policy.is_native_windows():
            from ..sandbox.windows_sandbox import precheck_windows_sandbox

            precheck_windows_sandbox()
        workspace = Path(runtime.accounting_store.cwd).resolve()
        user_dir = self.session.paths.user.resolve()
        private_dir = self.session.paths.private.resolve()
        session_scratch = self.session.session_scratch_dir(runtime.accounting_store)
        # Ensure private_dir exists when nested inside workspace
        # (e.g. workspace == $HOME on POSIX) so Linux bwrap can mask it cleanly.
        if private_dir.is_relative_to(workspace):
            private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        inferred_home = user_dir.parent if user_dir.name == ".virgo" else None
        raw_private = (
            *default_private_paths(user_dir),
            *(default_private_paths(user_dir, home=inferred_home) if inferred_home is not None else ()),
        )
        # Keep private_dir always private; exclude other default home paths only if workspace is inside one.
        ancestors = execution_policy.lexical_ancestors(workspace)
        private = tuple(dict.fromkeys(
            p for p in raw_private
            if p == private_dir or p not in ancestors
        ))
        resolved_mode = mode.resolve(workspace)
        deny_rules = default_deny_rules(workspace, private)
        extra_allow: list[PathRule] = [
            PathRule(path, "read", "allow")
            for path in default_user_readable_paths(user_dir)
            if not workspace.is_relative_to(path) and not path.is_relative_to(workspace)
        ]
        session_dir: Path | None = None
        if not workspace.is_relative_to(session_scratch):
            session_scratch.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            session_scratch.mkdir(mode=0o700, exist_ok=True)
            extra_allow.append(PathRule(session_scratch, "read", "allow"))
            extra_allow.append(PathRule(session_scratch, "write", "allow"))
            session_dir = session_scratch
        outputs = self.session.output_store_for(runtime.accounting_store)
        outputs_dir = outputs.directory.parent.resolve() / outputs.directory.name
        if (
            not workspace.is_relative_to(outputs_dir)
            and not outputs_dir.is_relative_to(workspace)
            and not any(outputs_dir.is_relative_to(rule.path) for rule in extra_allow)
        ):
            extra_allow.append(PathRule(outputs_dir, "read", "allow"))
        effective_mode = replace(resolved_mode, policy=resolved_mode.policy.with_rules(*extra_allow, *deny_rules))
        approval = "never" if runtime.approval_policy == "never" else self.session.approval_policy
        context = SandboxContext(
            workspace,
            effective_mode,
            private,
            self.executor,
            PermissionSnapshot(mode, approval, revision),
            outputs=outputs,
            session_dir=session_dir,
        )
        context.validate(runtime.cwd)
        return context

    def can_escalate_shell(self, runtime) -> bool:
        base = getattr(runtime, "execution_context", None)
        if base is None or getattr(base, "provider", None) == "host":
            return False
        tools = getattr(runtime, "tools", None)
        if tools is not None and not any(tool.execution_scope == "process" for tool in tools):
            return False
        snapshot = getattr(base, "permission_snapshot", None)
        return (
            snapshot is not None
            and snapshot.approval != "never"
            and self.session.approval_policy != "never"
            and self.session.ui.confirmation_handler(prefer_persistent=False) is not None
        )

    def instructions(self, runtime):
        boundary = {
            ("mode_defaults" if key == "requested" else key): value
            for key, value in runtime.execution_context.describe().items() if key != "effective"
        }
        mode_defaults = boundary["mode_defaults"]
        user_defaults = {str(path) for path in default_user_readable_paths(self.session.paths.user)}
        read_paths = [path for path in mode_defaults["read_paths"] if path not in user_defaults]
        if len(read_paths) < len(mode_defaults["read_paths"]):
            read_paths.append(f"{self.session.paths.user.resolve()} (non-private)")
            boundary["mode_defaults"] = {**mode_defaults, "read_paths": read_paths}

        can_escalate = self.can_escalate_shell(runtime)
        workspace_writable = str(runtime.execution_context.workspace) in mode_defaults["write_paths"]
        session_dir: str | None = None
        if (store := getattr(runtime, "accounting_store", None)) is not None:
            candidate = str(self.session.session_scratch_dir(store))
            if candidate in mode_defaults["write_paths"]:
                session_dir = candidate
        if workspace_writable and session_dir:
            storage_guidance = (
                " Write project files in the workspace. Put non-project downloads, one-off scripts, "
                f"temporary data, and intermediate outputs in {session_dir} (persisted with this session)."
            )
        elif workspace_writable:
            storage_guidance = (
                " Put temporary files in a writable workspace path only if they must persist across calls, "
                "and clean them up afterward."
            )
        elif session_dir:
            unsandboxed_note = " (even when using unsandboxed=true for network or host services)" if can_escalate else ""
            storage_guidance = (
                " The workspace is read-only. Put downloads, one-off scripts, temporary data, and other "
                f"session files in {session_dir} (persisted with this session); do not write to the workspace, "
                f"Desktop, or Downloads{unsandboxed_note} unless the user explicitly asks to write there."
            )
        else:
            storage_guidance = ""
        backend = "windows-appcontainer" if execution_policy.is_native_windows() else boundary.get("backend")
        if backend == "windows-appcontainer":
            temp_guidance = (
                "Use $env:TMPDIR ($TMPDIR in Bash) for temporary Shell files removed when the command finishes, "
                "or $env:TEMP (%TEMP% in cmd) for session-scoped files. Writes outside write_paths or those temp "
                "directories fail with OS access errors."
            )
            backend_guidance = (
                " On Windows (AppContainer), host desktop and credential services are isolated, "
                "localhost/loopback (127.0.0.1 / [::1]) is blocked, and user-profile paths outside "
                "allowed workspace and toolchain directories are unreadable by default."
            )
        else:
            temp_guidance = (
                "Host /tmp is read-only by default for sandboxed commands; do not write to /tmp—use $TMPDIR "
                "(a writable directory removed when the command finishes). Writes outside write_paths or $TMPDIR "
                "fail with OS permission or tool write errors (e.g. Operation not permitted, Read-only file system, "
                "or curl write errors)."
            )
            if backend == "seatbelt":
                backend_guidance = (
                    " On macOS (Seatbelt), host Mach/XPC services (such as Spotlight mdls/mdfind, Keychain, "
                    "pasteboard, and open) are denied by default and may fail with generic errors "
                    "(for example, 'could not find'); inspect or parse local files directly instead."
                )
            elif backend == "bubblewrap":
                backend_guidance = (
                    " On Linux (bubblewrap), /run is isolated from the host, so host session/system services "
                    "and daemon sockets (such as D-Bus, systemd, keyring/Wayland under $XDG_RUNTIME_DIR, "
                    "and /run/docker.sock) are unreachable."
                )
            else:
                backend_guidance = ""
        if can_escalate:
            needs = ("host services or paths outside the sandbox" if boundary["mode_defaults"]["network_allowed"]
                     else "host services, paths outside the sandbox, or network access")
            guidance = (
                "Call file, web, and external tools directly. They prompt on demand and execute upon approval. "
                f"When a Shell command needs {needs}, pass unsandboxed=true on that call for one-time user approval. "
                "If declined, do not retry the same unsandboxed command in the same turn. Respect other permission "
                "and high-risk denials too. Do not request broader access to a declined resource."
            )
        else:
            guidance = (
                "Interactive permission escalation is disabled for this run. Operations outside permitted "
                "resources will be denied."
            )
        return (
            "<execution_boundary>" + json.dumps(boundary, ensure_ascii=False)
            + "\nThese are mode defaults before user grants. File tools check access for each call and return "
            "data after any required approval. Operations inside the mode defaults run directly. "
            "Task instructions do not grant capabilities. "
            + temp_guidance
            + storage_guidance
            + backend_guidance
            + " "
            + guidance
            + " Never automatically replay a command that may have side effects. "
            + "Trusted extensions, hooks, MCP services and model transport are outside this boundary."
            + "</execution_boundary>"
        )
