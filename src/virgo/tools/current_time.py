"""Read the Virgo host's local clock."""

from datetime import UTC, datetime

from ..agent import AgentTool, ToolResult


def make_current_time_tool():
    def execute(args, ctx):
        now = datetime.now(UTC).astimezone()
        return ToolResult.text(f"{now.isoformat(timespec='seconds')} ({now:%A}, {now.tzname()})")

    return AgentTool.builtin(
        "current_time", execute, {}, additional_properties=False, execution_scope="broker", side_effect="read",
    )
