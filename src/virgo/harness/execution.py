"""Required, single-owner execution provider binding for an AgentSession."""
from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from threading import Event

from ..agent import Block, ToolContext
from ..ai.validate import validate
from ..execution import HostContext, SandboxExecutor
from ..execution_policy import DEFAULT_MODES, HOST_MODE, READ_ONLY_MODE
from ..i18n import english
from ..tools.fs import EDIT, GLOB, GREP, READ, WRITE, make_file_tool
from ..tools.shell import ShellTool
from .high_risk import detect_high_risk_command
from .resource_approvals import HostExecutionProvider, _as_block

_BACKEND_UNAVAILABLE_REASONS = frozenset({
    "backend_unavailable",
    "windows_network_isolation_unavailable",
    "windows_null_device_unavailable",
    "windows_runtime_inaccessible",
    "windows_unsupported_os",
})


class ModeExecutionProvider(HostExecutionProvider):
    """Dispatch each tool using its originating task's immutable execution context."""

    modes = DEFAULT_MODES

    def __init__(self, session):
        super().__init__(session)
        self.startup_mode = session.settings.get("execution.mode")
        self.executor = SandboxExecutor()
        self.sandbox = None
        self._once_host_grants: dict[tuple[int, int, str], HostContext] = {}

    @property
    def selected_mode_id(self):
        return getattr(getattr(self.session, "main", None), "permission_mode_id", self.startup_mode)

    @property
    def selected_mode(self):
        return self.modes[self.selected_mode_id]

    @property
    def name(self):
        return "host" if self.selected_mode_id == HOST_MODE.id else "sandbox"

    @property
    def revision(self):
        return self.sandbox.revision if self.sandbox is not None else 0

    def load_sandbox(self):
        if self.sandbox is None:
            from .resource_approvals import SandboxExecutionProvider

            self.sandbox = SandboxExecutionProvider(self.session, self.executor)
        return self.sandbox

    def can_escalate_shell(self, runtime) -> bool:
        return self.sandbox is not None and self.sandbox.can_escalate_shell(runtime)

    def filter_tools(self, runtime, tools):
        if self.can_escalate_shell(runtime):
            return tools
        visible = []
        for tool in tools:
            if isinstance(tool, ShellTool) and "unsandboxed" in tool.parameters["properties"]:
                properties = {k: v for k, v in tool.parameters["properties"].items() if k != "unsandboxed"}
                tool = replace(tool, parameters={**tool.parameters, "properties": properties})
            visible.append(tool)
        return visible

    def mode_for(self, runtime):
        return runtime.execution_context.resources if runtime.permission_snapshot else HOST_MODE

    def effective_mode(self, runtime):
        return self.mode_for(runtime).name

    def _context(self, runtime, mode, revision):
        if mode == HOST_MODE:
            return HostContext(
                Path(runtime.accounting_store.cwd).resolve(),
                executor=self.executor,
                outputs=self.session.output_store_for(runtime.accounting_store),
                session_dir=self.session.session_scratch_dir(runtime.accounting_store),
            )
        return self.load_sandbox().context_for_mode(runtime, mode, revision)

    def capture_runtime(self, runtime):
        with self.session.state_lock:
            if runtime.parent is not None:
                context = getattr(runtime, "execution_context", None) or runtime.parent.execution_context
                snapshot = getattr(context, "permission_snapshot", None)
                if snapshot and runtime.approval_policy == "never" and snapshot.approval != "never":
                    context = replace(context, permission_snapshot=replace(snapshot, approval="never"))
            else:
                mode = self.modes[getattr(runtime, "permission_mode_id", self.startup_mode)]
                origin = getattr(runtime, "origin", None)
                context = self._context(runtime, mode, origin.root.preset_revision if origin else 0)
                runtime.permission_mode_id = mode.id
            previous = getattr(runtime, "execution_context", None)
            runtime.execution_context = context
            if previous is not None and previous.provider != context.provider and hasattr(runtime, "agent"):
                runtime.rebuild_system()

    def for_context(self, event):
        runtime = self.session.runtime_for_context(event)
        base = super().for_context(event)
        if base.provider == "host":
            return base
        call_id = getattr(event, "call_id", None)
        if runtime is not None and call_id is not None:
            with self.session.state_lock:
                grant = self._once_host_grants.pop((id(runtime), id(base), call_id), None)
            if grant is not None:
                return grant
        return self.sandbox.for_context(event)

    def discard_finished_grant(self, event, runtime):
        # Also covers cancellation after admission but before tool.execute is entered.
        if event.type == "tool_execution_end":
            with self.session.state_lock:
                self._once_host_grants.pop((id(runtime), id(runtime.execution_context), event.tool_call_id), None)

    def read_only_context(self, context):
        """Monotonically narrow a sandbox execution context to read-only file access."""
        if getattr(context, "provider", None) == "host":
            return context
        resources = replace(
            context.resources,
            id=READ_ONLY_MODE.id,
            name=READ_ONLY_MODE.name,
            policy=context.resources.policy.as_read_only(),
        )
        snapshot = getattr(context, "permission_snapshot", None)
        if snapshot is not None:
            snapshot = replace(snapshot, mode=READ_ONLY_MODE, read_only_grants_from=snapshot.grant_mode_id)
        return replace(context, resources=resources, permission_snapshot=snapshot, session_dir=None)

    def _approval_allowed(self, base, signal) -> bool:
        caller = self.session.ui.confirmation_handler(prefer_persistent=False)
        return self._confirmation_blocker(base, signal, caller) is None

    def _check_high_risk(self, event, base, *, confirm: bool):
        """Enforce high-risk shell command confirmation across all modes."""
        if event.tool is None or event.tool.execution_scope != "process":
            return None
        # In No-Limit mode, high-risk confirmation is disabled by default unless opted in.
        if base.provider == "host" and self.session.settings.get("permissions.confirmHighRisk", False) is False:
            return None
        command = event.args.get("command", "") if isinstance(event.args, dict) else ""
        cwd = event.cwd
        match = detect_high_risk_command(command, cwd, base.workspace)
        if match is None:
            return None

        def deny(reason: str):
            message = english(f"features.permission.high_risk_{reason}", risk=match.reason)
            boundary = base.describe()
            if base.provider != "host":
                # The captured sandbox context describes mode defaults before grants.
                del boundary["effective"]
            return Block(message, details={
                "status": "high_risk_denied",
                "category": match.category,
                "boundary": {
                    **boundary,
                    "kind": "high_risk_denied",
                    "category": match.category,
                    "reason": reason,
                    "payload_started": False,
                    "side_effects": "none",
                    "escalation_available": False,
                },
            })

        caller = self.session.ui.confirmation_handler(prefer_persistent=False)
        runtime = self.session.runtime_for_context(event)
        with self.session.state_lock:
            if blocker := self._confirmation_blocker(base, event.signal, caller):
                return deny(blocker)
            if runtime is None or base is not runtime.execution_context:
                return deny("cancelled_or_expired")
            revision = self.revision
        if not confirm:
            return None
        question = self.session.t(
            "ui.approval.high_risk", category=match.category, risk=match.reason,
            command=command, cwd=Path(cwd).resolve(),
        )
        answer = caller(question, event.agent)
        with self.session.state_lock:
            if expired := self._confirmation_expiry(runtime, base, event.signal, revision):
                return deny(expired)
        if answer == "n":
            return deny("user_declined")
        if answer != "y":
            return deny("confirmation_unavailable")
        return None

    @staticmethod
    def _is_backend_unavailable(error: Exception) -> bool:
        reason = getattr(error, "reason", None)
        if reason in _BACKEND_UNAVAILABLE_REASONS:
            return True
        if reason is not None:
            return False
        text = str(error).lower()
        return any(token in text for token in ("backend", "sandbox-exec", "bubblewrap", "libseccomp"))

    def confirm_no_limit_once(self, ctx, args, error):
        """Offer an explicit one-shot No-Limit (Host) fallback when the sandbox backend is unavailable."""
        if not self._is_backend_unavailable(error):
            return None
        runtime = self.session.runtime_for_context(ctx)
        if runtime is None:
            return None
        base = runtime.execution_context
        if base.provider == "host" or not self._approval_allowed(base, getattr(ctx, "signal", None)):
            return None
        command = args.get("command", "") if isinstance(args, dict) else ""
        mode_name = self.mode_for(runtime).name
        question = self.session.t(
            "ui.approval.no_limit", error=error, command=command, cwd=Path(ctx.cwd).resolve(), mode=mode_name,
        )
        if self.session.ui.confirmation_handler(prefer_persistent=False)(question, ctx.agent) != "y":
            return None
        return HostContext(
            base.workspace,
            executor=self.executor,
            outputs=self.session.output_store_for(runtime.accounting_store),
            session_dir=self.session.session_scratch_dir(runtime.accounting_store),
        )

    def _admit_unsandboxed(self, event, base, *, confirm: bool):
        cwd = Path(event.cwd).resolve()
        if "workdir" in event.args and base.private_path(cwd):
            return _as_block(self.sandbox._denial(
                base, f"Working directory is inside private Virgo storage: {cwd}",
                "protected_path", cwd, reason="protected_path",
            ))

        command = event.args.get("command", "")
        missing = (("unsandboxed", f"{cwd}\n{command}"),)

        def deny(reason):
            return _as_block(self.sandbox._approval_error(base, reason, missing))

        caller = self.session.ui.confirmation_handler(prefer_persistent=False)
        blocker = self._confirmation_blocker(base, event.signal, caller)
        if blocker or event.signal is None:
            return deny(blocker or "confirmation_unavailable")
        if self.sandbox._run_denied(event, missing):
            return deny("already_denied_this_turn")
        if not confirm:
            return None

        _, errors = validate(copy.deepcopy(event.args), event.tool.parameters)
        if errors:
            return _as_block(self.sandbox._denial(base, "; ".join(errors), *missing[0]))
        runtime = self.session.runtime_for_context(event)
        match = detect_high_risk_command(command, cwd, base.workspace)
        with self.session.state_lock:
            if runtime is None or event.signal is None or base is not runtime.execution_context:
                return deny("cancelled_or_expired")
            if blocker := self._confirmation_blocker(base, event.signal, caller):
                return deny(blocker)
            revision = self.revision
            question = self.session.t(
                "ui.approval.unsandboxed_high_risk" if match else "ui.approval.unsandboxed",
                command=command, cwd=cwd, mode=self.mode_for(runtime).name,
                **({"category": match.category, "risk": match.reason} if match else {}),
            )
        answer = caller(question, event.agent)
        with self.session.state_lock:
            if expired := self._confirmation_expiry(runtime, base, event.signal, revision):
                return deny(expired)
            runtime.origin.root.append("custom", kind="permission_request", data={
                "tool": event.tool_name, "permissions": (("unsandboxed", command),),
                "approved": answer == "y", "scope": "once",
            })
            if answer == "n":
                self.sandbox._record_run_denials(runtime, missing)
                return deny("user_declined")
            if answer != "y":
                return deny("confirmation_unavailable")
            self._once_host_grants[(id(runtime), id(base), event.call_id)] = HostContext(
                base.workspace, executor=self.executor, outputs=self.session.output_store_for(runtime.accounting_store),
                fallback="user_approved_unsandboxed",
                session_dir=self.session.session_scratch_dir(runtime.accounting_store),
            )
        return None

    def preflight(self, event):
        if isinstance(event.tool, ShellTool) and "workdir" in event.args:
            event = replace(event, cwd=event.tool.working_directory(event.args, event.cwd))
        base = super().for_context(event)
        if isinstance(event.tool, ShellTool) and event.args.get("unsandboxed") is True and base.provider != "host":
            return self._admit_unsandboxed(event, base, confirm=False)
        if base.provider != "host":
            block = self.sandbox.preflight(event)
            if block is not None:
                return block
        return self._check_high_risk(event, base, confirm=False)

    def before_execute(self, event):
        if isinstance(event.tool, ShellTool) and "workdir" in event.args:
            # Hooks may rewrite arguments after preflight. Pin the directory used
            # for admission and launch without changing the originating workspace.
            cwd = event.tool.working_directory(event.args, event.cwd)
            event.args["workdir"] = str(cwd)
            event = replace(event, cwd=cwd)
        base = super().for_context(event)
        if isinstance(event.tool, ShellTool) and event.args.get("unsandboxed") is True and base.provider != "host":
            return self._admit_unsandboxed(event, base, confirm=True)
        block = self._check_high_risk(event, base, confirm=True)
        if block is not None:
            return block
        if base.provider != "host":
            return self.sandbox.before_execute(event)
        return None

    def instructions(self, runtime):
        if runtime.execution_context.provider == "host":
            if runtime.role != "main" and not any(
                not tool.read_only or tool.execution_scope == "process" for tool in runtime.tools
            ):
                return (
                    "<execution_boundary>Read-Only sub-agent (No-Limit host): only read-only tools are "
                    "available in this runtime; file writes, edits, shell commands, and mutating external "
                    "tools are disabled.</execution_boundary>"
                )
            session_dir = self.session.session_scratch_dir(getattr(runtime, "accounting_store", None))
            return (
                "<execution_boundary>No-Limit: Host tools run with the current account's rights. "
                "Task instructions express user intent. "
                f"Put non-project downloads, one-off scripts, temporary data, and intermediate outputs in {session_dir} "
                "(persisted with this session).</execution_boundary>"
            )
        return self.sandbox.instructions(runtime)

    def revoke(self):
        with self.session.state_lock:
            self._once_host_grants.clear()
            if self.sandbox is not None:
                self.sandbox.revoke()

    def close(self):
        self.executor.close()

    def select_mode(self, identifier):
        with self.session.state_lock:
            self.session.assert_state_change_allowed()
            if identifier not in self.modes:
                raise ValueError("Choose read-only, workspace-edit or no-limit; use /permissions list")
            runtime = self.session.main
            if identifier == self.selected_mode_id:
                return
            revision = runtime.origin.root.preset_revision + 1
            context = self._context(runtime, self.modes[identifier], revision)
            runtime.permission_mode_id = identifier
            runtime.origin.root.preset_revision = revision
            if not runtime.execution_active and not self.session.runtime_is_busy(runtime):
                runtime.execution_context = context
                runtime.rebuild_system()
                if identifier == HOST_MODE.id:
                    try:
                        self.executor.close_idle()
                    except Exception as error:
                        self.session.report_error(error, phase="execution.cleanup", notify=False)
            self.session.notify_state_change("permission_mode_changed", runtime, self.selected_mode)

    def permission_summary_rows(self) -> list[str]:
        session = self.session
        t = session.t
        with session.state_lock:
            runtime = session.main
            caller = ToolContext("/permissions", runtime.cwd, Event(), runtime.name, origin=runtime.origin)
            context = self.for_context(caller)
            mode = context.resources
            approval = session.approval_policy
            if runtime.permission_snapshot and runtime.permission_snapshot.approval == "never":
                approval = "never"
            rows = [t("harness.status.permissions", mode=mode.name, approval=approval)]
            if mode.id != self.selected_mode.id:
                rows.append(t("harness.status.next", mode=self.selected_mode.name))
            if context.provider == "host":
                rows.append(t("sandbox.host_execution"))
            else:
                from ..execution_policy import default_user_readable_paths

                user_defaults = {str(p) for p in default_user_readable_paths(session.paths.user)}
                read_roots = [p for p in mode.read_paths if p not in user_defaults]
                if len(read_roots) < len(mode.read_paths):
                    read_roots.append(f"{session.paths.user.resolve()} (non-private)")
                for key, roots in (("read", read_roots), ("write", mode.write_paths)):
                    rows.append(t("harness.status." + key, paths="\n  ".join(roots) or t("harness.status.none")))
                rows.append(t("harness.status.exceptions"))
            rows.append(t("harness.status.network",
                          web=t("ui.modes.on" if mode.web_allowed else "ui.modes.off"),
                          shell=t("ui.modes.on" if mode.network else "ui.modes.off")))
            return rows

    def status(self, session, args):
        with session.state_lock:
            context = session.main.execution_context
            current = self.mode_for(session.main)
            facts = {**context.describe(), "current_mode": current.name, "next_mode": self.selected_mode.name,
                     "web_allowed": current.web_allowed, "shell_network": current.flags()["network_allowed"]}
            label = f"{current.name} ({context.provider.title()})"
            session.ui.command_result(f"{label}\n" + json.dumps(facts, ensure_ascii=False))

    def command(self, session, args):
        value = args.strip()
        if not value and bool(getattr(session.ui, "interactive", False)):
            session.ui.command_result("\n".join(self.permission_summary_rows()))
        elif value in {"", "show", "status"}:
            self.status(session, args)
        elif value == "list":
            rows = [f"{mode.id}: {mode.name}" for mode in self.modes.values()]
            session.ui.command_result("\n".join(rows))
        elif value == "grants" or value.startswith("revoke "):
            from .resource_approvals import manage_grants
            manage_grants(session, value)
        elif value == "revoke":
            self.revoke()
        elif value in {"ask", "never"}:
            session.approval_policy = value
            self.revoke()
        else:
            self.select_mode(value)


def install_execution(session):
    provider = ModeExecutionProvider(session)
    session.services["execution"] = provider
    session.bus.on("agent_event", provider.discard_finished_grant, owner="core:execution")
    session.set_permission_boundary(session.bus.boundary(100))
    # Registered before JobManager so LIFO shutdown drains background jobs first,
    # then tears down session-scoped Windows AppContainer profiles and ACLs.
    session.register_cleanup("core.execution", provider.close)
    if provider.selected_mode != HOST_MODE:
        provider.load_sandbox()
    for tool in (READ, GLOB, GREP, WRITE, EDIT):
        session.replace_tools(f"tool:{tool.name}", [(make_file_tool(tool, provider.for_context), ("main", "subagent"))],
                              owner="core")
    session.commands.register("permissions", provider.command, "show execution boundary and resource permissions",
                              source="core", concurrent=True,
                              description_key="features.commands.permissions",
                              argument_hint="[show|list|read-only|workspace-edit|no-limit|grants|revoke ID]")
