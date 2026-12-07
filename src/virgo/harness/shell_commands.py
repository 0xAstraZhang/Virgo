"""Per-session shell selection, shared by fullscreen and plain slash commands."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

from ..tools.shell import Shell, discover_shells, make_shell_tool, preferred_shells, probe_shell
from .contracts import BackgroundLauncher
from .extensions import ROLES_ALL


class ShellSelection:
    def __init__(
        self,
        session,
        catalog: tuple[Shell, ...] | None = None,
        *,
        background_launcher: BackgroundLauncher | None = None,
    ):
        self.session = session
        self._background_launcher = background_launcher
        # Startup authority is a ceiling; later probes also check the current
        # policy so neither direction of a mode change broadens authority.
        self._probe_versions = session.settings.get("execution.mode") == "no-limit"
        # Share only the startup snapshot; each session owns its selection and additions.
        # Discover candidate paths without executing them so startup only probes
        # the selected interpreter; remaining candidates are probed lazily on /shell.
        self.catalog = tuple(discover_shells(execute=False)) if catalog is None else tuple(catalog)
        self.available = list(self.catalog)
        self._probed: set[str] = {
            os.path.normcase(shell.executable) for shell in self.available if shell.version != "unknown"
        }
        self._catalog_probed = (not self._can_probe) or all(
            os.path.normcase(shell.executable) in self._probed for shell in self.available
        )
        self.current: Shell | None = None
        choice = os.environ.get("VIRGO_SHELL") or session.settings.get("shell.executable", "auto")
        try:
            self.current = self.probe_default() if choice == "auto" else self.probe(choice)
            self.remember(self.current)
        except (ValueError, TypeError) as error:
            self.current = None
            session.ui.print(session.t("harness.shell.unavailable", error=error), "warn")
        if catalog is None:
            self.catalog = tuple(self.available)

    @property
    def _can_probe(self) -> bool:
        return self._probe_versions and self.session.services["execution"].name == "host"

    def set_background_launcher(self, launcher: BackgroundLauncher | None) -> None:
        """Bind or clear optional background command execution and refresh shell tools."""
        if self._background_launcher is launcher:
            return
        self._background_launcher = launcher
        self.install_tools()

    def probe(self, value: str) -> Shell:
        return probe_shell(value, t=self.session.t, execute=self._can_probe)

    def probe_default(self) -> Shell:
        failed: set[str] = set()
        try:
            for candidate in preferred_shells(self.available):
                try:
                    return self.probe(candidate.executable)
                except ValueError:
                    failed.add(os.path.normcase(candidate.executable))
            raise ValueError(self.session.t("tools.shell.none_available"))
        finally:
            if failed:
                self.available = [
                    shell for shell in self.available if os.path.normcase(shell.executable) not in failed
                ]

    def available_shells(self) -> list[Shell]:
        if not self._catalog_probed and self._can_probe:
            self._probe_catalog()
        return list(self.available)

    def _probe_catalog(self) -> None:
        pending = [shell for shell in self.available if os.path.normcase(shell.executable) not in self._probed]
        probed: dict[str, Shell | None] = {}
        if pending:
            def _try_probe(shell: Shell) -> tuple[str, Shell | None]:
                key = os.path.normcase(shell.executable)
                try:
                    return key, self.probe(shell.executable)
                except ValueError:
                    return key, None

            if len(pending) > 1:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(_try_probe, pending))
            else:
                results = [_try_probe(pending[0])]
            probed.update(results)

        updated: list[Shell] = []
        for shell in self.available:
            key = os.path.normcase(shell.executable)
            resolved = probed[key] if key in probed else shell
            if resolved is None:
                continue
            if resolved.version != "unknown":
                self._probed.add(os.path.normcase(resolved.executable))
            updated.append(resolved)
        self.available = updated
        self._catalog_probed = True

    def remember(self, shell: Shell) -> None:
        key = os.path.normcase(shell.executable)
        if shell.version != "unknown":
            self._probed.add(key)
        for index, item in enumerate(self.available):
            if os.path.normcase(item.executable) == key:
                self.available[index] = shell
                return
        self.available.append(shell)

    def install_tools(self) -> None:
        s = self.session
        tools = []
        if self.current is None:
            s.replace_tools("shell", tools, owner="core.shell")
            return
        launcher = self._background_launcher

        def execution(ctx):
            return s.services["execution"].for_context(ctx)

        def on_unavailable(ctx, args, error):
            provider = s.services["execution"]
            handler = getattr(provider, "confirm_no_limit_once", None)
            return handler(ctx, args, error) if callable(handler) else None

        if launcher is not None:
            # Children keep a foreground-only shell; the main runtime may background a command.
            tools.append((make_shell_tool(self.current, execution=execution, on_unavailable=on_unavailable), ("subagent",)))
            tools.append((make_shell_tool(self.current, launcher, execution=execution, on_unavailable=on_unavailable), ("main",)))
        else:
            tools.append((make_shell_tool(self.current, execution=execution, on_unavailable=on_unavailable), ROLES_ALL))
        s.replace_tools("shell", tools, owner="core.shell")

    def select(self, shell: Shell, *, automatic=False) -> None:
        s = self.session
        with s.state_lock:
            if s.busy:
                raise ValueError(s.t("harness.shell.busy"))
            # Save first so a settings-write failure leaves the live binding and prompt intact.
            s.settings.save_user({"shell": {"executable": "auto" if automatic else shell.executable}})
            self.current = shell
            self.remember(shell)
            self.install_tools()
            s.main.tools = s.tools_for("main")
            s.main.agent.cfg.tools = s.main.tools
            s.main.rebuild_system()
            try:
                s.store.append("custom", kind="shell_change", data={
                    "shell": shell.kind, "executable": shell.executable, "version": shell.version,
                })
            except OSError as error:
                s.ui.print(s.t("harness.shell.record_failed", error=error), "warn")


def configure_shell(session, args: str) -> None:
    service = session.services["shell"]
    if session.busy:
        session.ui.print(session.t("harness.shell.busy"), "error")
        return
    choice = args.strip()
    if len(choice) >= 2 and choice[0] == choice[-1] and choice[0] in {"'", '"'}:
        choice = choice[1:-1]
    try:
        automatic = choice == "auto"
        if not choice:
            current = service.current
            options = service.available_shells()
            # Keep the selected interpreter first so Enter preserves it.
            options.sort(key=lambda shell: shell != current)
            labels = [("✓ " if shell == current else "") + shell.label for shell in options]
            if not session.ui.interactive:
                session.ui.print(session.t("harness.shell.current", shell=current.label if current else session.t("common.unavailable")))
                session.ui.print(session.t("harness.shell.available", shells="\n".join(labels), usage=session.t("harness.shell.usage")))
                return
            if not options:
                session.ui.print(session.t("harness.shell.none"), "error")
                return
            label = session.ui.select(session.t("harness.shell.picker"), labels)
            if label is None:
                session.ui.print(session.t("harness.shell.kept"), "dim")
                return
            shell = options[labels.index(label)]
            # It may have disappeared while the picker was open.
            shell = service.probe(shell.executable)
        else:
            shell = service.probe_default() if automatic else service.probe(choice)
        service.select(shell, automatic=automatic)
    except (ValueError, OSError) as error:
        session.ui.print(session.t("harness.shell.failed", error=error, usage=session.t("harness.shell.usage")), "error")
        return
    session.ui.print(
        session.t("harness.shell.saved", label=shell.label, tool=shell.tool_name, syntax=shell.syntax), "ok"
    )
