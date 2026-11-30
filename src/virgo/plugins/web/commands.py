"""Shared web capability selection commands (/search and /fetch)."""

from __future__ import annotations

from ...harness.extensions import ROLES_ALL
from .service import web_service


def configure_web(api, args: str, service_name: str) -> None:
    service = api.services.get(service_name)
    if service is None:
        api.ui.print(api.t(f"harness.{service_name}.disabled"), "error")
        return
    choices = ("auto", service.default_backend, "deepseek", "off")
    choice_map = {api.t(f"harness.{service_name}.choice.{choice}"): choice for choice in choices}
    usage = api.t(f"harness.{service_name}.usage")
    choice = args.strip().lower()
    if not choice:
        if not api.ui.interactive:
            detail = ""
            if service_name == "fetch":
                runtime = api.current_runtime() if hasattr(api, "current_runtime") else None
                paths = web_service(api).paths_for(runtime)
                if paths:
                    detail = "\n" + api.t("harness.fetch.paths", paths=paths)
            api.ui.print(api.t(f"harness.{service_name}.current", selection=service.selection, detail=detail, usage=usage))
            return
        selected = api.ui.select(
            api.t(f"harness.{service_name}.picker", selection=service.selection),
            list(choice_map),
        )
        if selected is None:
            api.ui.print(api.t(f"harness.{service_name}.kept", selection=service.selection), "dim")
            return
        choice = choice_map.get(selected, "")
    if choice == "ds":
        choice = "deepseek"
    elif service_name == "search" and choice == "ddg":
        choice = "duckduckgo"
    if choice not in choice_map.values():
        api.ui.print(usage, "error")
        return
    try:
        service.set_selection(choice)
    except (ValueError, OSError) as error:
        api.ui.print(api.t(f"harness.{service_name}.failed", error=error), "error")
        return
    api.ui.print(api.t(f"harness.{service_name}.saved", selection=service.selection), "ok")


def register(service, description, **command_options):
    api, name = service.api, service.operation
    api.services[name] = service
    web_service(api)
    api.register_tool(service.tool, roles=ROLES_ALL)
    api.register_command(
        name, lambda _session, args: configure_web(api, args, name), description,
        description_key=f"features.commands.{name}", **command_options,
    )
