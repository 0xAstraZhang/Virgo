"""Fullscreen browser for saved sessions across workspaces."""

from __future__ import annotations

import time
from collections import defaultdict
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

from ..i18n import tr
from .choices import PickerRow, relative_time
from .selection import SelectionScreenMixin


def session_key(item: dict) -> Path | str:
    """Address live memory stores without pretending they have a filesystem path."""
    return Path(item["path"]) if item["path"] is not None else f"memory:{item['id']}"


def workspace_name(cwd: str | Path, owner=None) -> str:
    value = str(cwd)
    home = str(Path.home())
    if value == home or value.startswith((home + "/", home + "\\")):
        value = "~" + value[len(home) :]
    return " ".join(value.split()) or tr(owner, "ui.sessions.unknown_workspace")


class SessionList(OptionList):
    """Keep page navigation on sessions when a workspace header borders a page."""

    def action_page_up(self) -> None:
        super().action_page_up()
        if self.highlighted is None:
            self.action_first()

    def action_page_down(self) -> None:
        super().action_page_down()
        if self.highlighted is None:
            self.action_last()

    def on_resize(self) -> None:
        self.call_after_refresh(self.scroll_to_highlight)


class SessionPicker(SelectionScreenMixin, ModalScreen[Path | str | None]):
    """`g` changes grouping; dismisses a path, ``"new"``, or None."""

    class GroupingChanged(Message):
        def __init__(self, grouped: bool) -> None:
            self.grouped = grouped
            super().__init__()

    class DeleteRequested(Message):
        def __init__(self, path: Path) -> None:
            self.path = path
            super().__init__()

    CSS = """
    SessionPicker { align: left top; background: $background; color: $foreground; }
    SessionPicker #session-browser { width: 100%; height: 100%; padding: 1 2; }
    SessionPicker #session-columns { height: 1; text-style: dim; }
    SessionPicker #session-list { height: 1fr; max-height: 100%; border: none; padding: 0;
        margin: 0; background: $background; scrollbar-size: 0 0; }
    SessionPicker #session-list:focus { border: none; background-tint: transparent; }
    SessionPicker #session-list > .option-list--option { padding: 0; text-style: dim; }
    SessionPicker #session-list > .option-list--option-disabled { color: #2563EB; text-style: not dim; }
    SessionPicker #session-list > .option-list--option-highlighted,
    SessionPicker #session-list:focus > .option-list--option-highlighted {
        background: #7C3AED; color: #FFFFFF; text-style: bold not dim;
    }
    SessionPicker #session-empty { height: 1fr; padding-top: 1; text-style: dim; }
    SessionPicker #session-footer { height: auto; margin-top: 1; }
    """
    BINDINGS = [
        Binding("escape", "cancel", show=False),
        Binding("g", "toggle_group", show=False),
        Binding("n", "new", show=False),
        Binding("ctrl+x", "delete", show=False),
    ]

    def __init__(
        self,
        sessions: list[dict],
        *,
        current_path: Path | str | None = None,
        grouped: bool = True,
        current_status: str = "Ready",
    ):
        super().__init__()
        self.sessions = sessions
        self.current_path = current_path
        self.grouped = grouped
        self.current_status = current_status
        self._rows: dict[str, dict] = {}
        self._selected_id: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="session-browser"):
            yield Static(
                PickerRow(
                    tr(self, "ui.sessions.column_session"),
                    tr(self, "ui.sessions.column_status"),
                    tr(self, "ui.sessions.column_updated"),
                    heading=True,
                ),
                id="session-columns",
            )
            yield SessionList(id="session-list")
            yield Static(tr(self, "ui.sessions.empty"), id="session-empty", markup=False)
            yield Static(id="session-footer")

    def on_mount(self) -> None:
        self._rebuild(self.current_path)
        self.query_one("#session-list", OptionList).focus()

    def _row(self, item: dict, *, selected: bool = False) -> PickerRow:
        current = self.current_path is not None and str(session_key(item)) == str(self.current_path)
        return PickerRow(
            (item.get("title") if item.get("title") != "(empty)" else None)
            or tr(self, "ui.sessions.untitled"),
            self.current_status if current else item.get("status", tr(self, "ui.state.saved")),
            relative_time(item.get("mtime", time.time()), owner=self),
            selected=selected,
        )

    def _rebuild(self, selected_path: Path | str | None = None) -> None:
        choices = self.query_one("#session-list", OptionList)
        choices.clear_options()
        self._selected_id = None
        self._rows = {}
        rows = sorted(self.sessions, key=lambda item: (-item.get("mtime", 0), str(session_key(item))))
        if self.grouped:
            workspaces: dict[str, list[dict]] = defaultdict(list)
            for item in rows:
                workspaces[str(item.get("cwd", ""))].append(item)
            groups = sorted(
                workspaces.items(),
                key=lambda pair: (-max(item.get("workspace_created_at", 0) for item in pair[1]), pair[0]),
            )
        else:
            groups = [("", rows)]
        options = []
        for number, (cwd, items) in enumerate(groups):
            if self.grouped:
                if number:
                    options.append(Option(Text(""), disabled=True))
                options.append(
                    Option(Text(workspace_name(cwd, self), no_wrap=True, overflow="ellipsis"), disabled=True)
                )
            for item in items:
                key = str(session_key(item))
                self._rows[key] = item
                options.append(Option(self._row(item), id=key))
        choices.add_options(options)
        choices.display = bool(rows)
        self.query_one("#session-empty").display = not rows
        self.query_one("#session-columns").display = bool(rows)
        self.query_one("#session-footer", Static).update(
            Text.assemble(
                ("Esc", "bold"),
                tr(self, "ui.sessions.back"),
                ("↑/↓", "bold"),
                tr(self, "ui.sessions.select"),
                ("Enter", "bold"),
                tr(self, "ui.sessions.open"),
                ("G", "bold"),
                tr(self, "ui.sessions.ungroup") if self.grouped else tr(self, "ui.sessions.group"),
                ("N", "bold"),
                tr(self, "ui.sessions.new"),
                ("Ctrl+X", "bold"),
                tr(self, "ui.sessions.trash"),
            )
        )
        if selected_path is not None and str(selected_path) in self._rows:
            choices.highlighted = choices.get_option_index(str(selected_path))
        else:
            choices.action_first()
        self._update_selection()

    def refresh_sessions(self, sessions: list[dict], current_path: Path | str | None) -> None:
        selected = self.selected_path
        self.sessions = sessions
        self.current_path = current_path
        self._rebuild(selected)

    def remove_session(self, path: Path) -> None:
        """Remove a trashed session, keeping selection next to the removed row."""
        key = str(path)
        if key not in self._rows:
            return
        selected_path = self.selected_path
        if selected_path == path:
            keys = list(self._rows)
            index = keys.index(key)
            keys.remove(key)
            selected_path = session_key(self._rows[keys[min(index, len(keys) - 1)]]) if keys else None
        self.sessions = [item for item in self.sessions if str(session_key(item)) != key]
        if self.current_path == path:
            self.current_path = None
        self._rebuild(selected_path)

    @property
    def selected_path(self) -> Path | str | None:
        choices = self.query_one("#session-list", OptionList)
        if choices.highlighted is None:
            return None
        key = choices.get_option_at_index(choices.highlighted).id
        return session_key(self._rows[key]) if key in self._rows else None

    def _update_selection(self) -> None:
        choices = self.query_one("#session-list", OptionList)
        path = self.selected_path
        selected_id = str(path) if path is not None else None
        if self._selected_id == selected_id:
            return
        if self._selected_id in self._rows:
            choices.replace_option_prompt(self._selected_id, self._row(self._rows[self._selected_id]))
        if selected_id is not None:
            choices.replace_option_prompt(selected_id, self._row(self._rows[selected_id], selected=True))
        self._selected_id = selected_id

    def set_current_status(self, status: str) -> None:
        if self.current_status == status:
            return
        self.current_status = status
        key = str(self.current_path)
        if key in self._rows:
            self.query_one("#session-list", OptionList).replace_option_prompt(
                key,
                self._row(self._rows[key], selected=key == self._selected_id),
            )

    def set_statuses(self, statuses: dict[str, str]) -> None:
        choices = self.query_one("#session-list", OptionList)
        for key, item in self._rows.items():
            status = statuses.get(key, tr(self, "ui.state.saved"))
            if item.get("status", tr(self, "ui.state.saved")) != status:
                item["status"] = status
                choices.replace_option_prompt(key, self._row(item, selected=key == self._selected_id))

    @on(OptionList.OptionHighlighted, "#session-list")
    def highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._update_selection()

    @on(OptionList.OptionSelected, "#session-list")
    def selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id in self._rows:
            path = session_key(self._rows[event.option_id])
            self.dismiss(path)

    def action_toggle_group(self) -> None:
        path = self.selected_path
        self.grouped = not self.grouped
        self._rebuild(path)
        self.post_message(self.GroupingChanged(self.grouped))

    def action_new(self) -> None:
        self.dismiss("new")

    def action_delete(self) -> None:
        path = self.selected_path
        if isinstance(path, Path):
            self.post_message(self.DeleteRequested(path))

    def action_cancel(self) -> None:
        self.dismiss(None)
