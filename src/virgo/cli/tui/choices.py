"""Compact choices shared by slash completion and inline login prompts."""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Self

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, RenderResult
from rich.table import Table
from rich.text import Text
from textual import on
from textual.containers import Vertical
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option, OptionDoesNotExist

from ..i18n import tr


def relative_time(timestamp: float, *, now: float | None = None, owner=None) -> str:
    seconds = max(0, int((time.time() if now is None else now) - timestamp))
    for duration, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= duration:
            return tr(
                owner,
                "ui.sessions.time_ago",
                count=seconds // duration,
                unit=tr(owner, "ui.sessions.unit." + unit),
            )
    return tr(owner, "ui.sessions.now")


def _columns(width: int) -> tuple[int, int, int]:
    """Keep useful title space on narrow terminals; dates remain visible."""
    updated = min(10, max(1, width // 4))
    status = 9 if width >= 48 else 0
    return max(1, width - updated - status - (4 if status else 2)), status, updated


def _cell(value: str, width: int, *, right: bool = False) -> Text:
    cell = Text(
        value.replace("\n", " ").replace("\r", " ").replace("\t", " "), no_wrap=True, overflow="ellipsis"
    )
    cell.truncate(width, overflow="ellipsis", pad=not right)
    if right:
        cell.pad_left(max(0, width - cell.cell_len))
    return cell


@dataclass(frozen=True)
class PickerRow:
    title: str
    status: str
    updated: str
    selected: bool = False
    heading: bool = False

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        title_width, status_width, updated_width = _columns(max(1, options.max_width))
        prefix = "  " if self.heading else ("› ○ " if self.selected else "  ○ ")
        line = _cell(prefix + self.title, title_width)
        if status_width:
            line.append("  ")
            line.append_text(_cell(self.status, status_width))
        line.append("  ")
        line.append_text(_cell(self.updated, updated_width, right=True))
        yield line


class PickerList(OptionList):
    """Replace a browser's rows and retain the highlight by stable option ID."""

    @property
    def selected_id(self) -> str | None:
        option = self.highlighted_option
        return option.id if option is not None else None

    def replace_rows(self, rows: list[Option], preferred_id: str | None) -> None:
        self.set_options(rows)
        self.display = bool(rows)
        if preferred_id is not None:
            try:
                self.highlighted = self.get_option_index(preferred_id)
                return
            except OptionDoesNotExist:
                pass
        self.action_first()


class PromptPanel(Vertical):
    """Keep a short question on the border and wrap longer questions inside it."""

    prompt_title = ""

    def set_prompt_title(self, title: str) -> None:
        self.prompt_title = title
        # Two corners, two rule cells and two spaces surround Textual's border title.
        fits = "\n" not in title and cell_len(title.expandtabs(4)) <= self.app.size.width - 6
        self.border_title = Text(title) if title and fits else None
        question = self.query_one(".prompt-title", Static)
        question.display = bool(title) and not fits
        if question.display:
            question.update(title)

    def on_resize(self) -> None:
        if self.prompt_title:
            self.set_prompt_title(self.prompt_title)


@dataclass(frozen=True)
class CommandChoice:
    """Two independent columns, so description continuations retain their indent."""

    command: str
    description: str

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        width = max(1, options.max_width)
        command_width = min(18, max(1, (width - 1) // 3))
        columns = Table.grid(padding=(0, 1), expand=True)
        columns.add_column(width=command_width, overflow="fold")
        columns.add_column(ratio=1, overflow="fold")
        columns.add_row(
            Text(self.command, overflow="fold"),
            Text(self.description.replace("\n", " "), overflow="fold"),
        )
        yield columns


class ChoiceList(OptionList):
    """Wrap choices to the available width, with selection driving immediate scrolling."""

    DEFAULT_CSS = """
    ChoiceList { text-wrap: wrap; text-overflow: fold; scrollbar-size: 0 0; }
    ChoiceList > .option-list--option-highlighted,
    ChoiceList:focus > .option-list--option-highlighted {
        background: #7C3AED;
        color: #FFFFFF;
        text-style: bold;
    }
    """

    def add_options(self, new_options: Iterable[Option | Text | str | None]) -> Self:
        choices = []
        for item in new_options:
            if item is None:
                choices.append(None)
                continue
            option = item if isinstance(item, Option) else Option(item)
            prompt = option.prompt
            if isinstance(prompt, CommandChoice):
                choices.append(option)
                continue
            if isinstance(prompt, Text):
                text = prompt.copy()
                if "\n" in text.plain:
                    text = Text(text.plain.replace("\n", " "), style=text.style)
            else:
                text = Text(str(prompt).replace("\n", " "))
            text.no_wrap = False
            text.overflow = "fold"
            choices.append(Option(text, id=option.id, disabled=option.disabled))
        super().add_options(choices)
        if self.is_mounted and self.highlighted is None and self.option_count:
            self.action_first()
        return self

    def on_resize(self) -> None:
        self.call_after_refresh(self.scroll_to_highlight)

    def move_selection(self, direction: int) -> bool:
        if not self.display or not self.option_count:
            return False
        if direction < 0:
            self.action_cursor_up()
        else:
            self.action_cursor_down()
        # OptionList scrolls the selected row with animate=False and immediate=True.
        # Calling it even at a clamped boundary also keeps selection visible after resize.
        self.scroll_to_highlight()
        return True


class MarkedChoiceList(ChoiceList):
    """Show a cursor beside the highlighted choice in a short dock menu."""

    _marked_index: int | None = None

    def clear_options(self) -> Self:
        self._marked_index = None
        return super().clear_options()

    def set_choices(self, rows: list[tuple[str, str | Text]], highlighted: int) -> None:
        self._marked_index = highlighted
        self.set_options(
            Option(Text.assemble("› " if index == highlighted else "  ", label), id=choice_id)
            for index, (choice_id, label) in enumerate(rows)
        )
        self.highlighted = highlighted

    @on(OptionList.OptionHighlighted)
    def update_marker(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        previous = self._marked_index
        if previous is None or previous == event.option_index or event.option is not self.highlighted_option:
            return
        for index, prefix in ((previous, "  "), (event.option_index, "› ")):
            label = self.get_option_at_index(index).prompt[2:]
            self.replace_option_prompt_at_index(index, Text.assemble(prefix, label))
        self._marked_index = event.option_index
