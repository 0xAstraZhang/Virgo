"""Build diagnostic test failures and read their durable records."""

from tests.support.persistence import diagnostic_records


def session_records(session):
    return diagnostic_records(session.diagnostics.path)


def chained_error(message: str, cause: Exception) -> RuntimeError:
    try:
        raise cause
    except Exception:
        try:
            raise RuntimeError(message) from cause
        except RuntimeError as error:
            return error


def inject_tool_failure(tool, stage, fail):
    """Install the failing callback and return any AgentConfig hook overrides."""
    if stage == "prepare":
        tool.prepare_arguments = fail
    elif stage == "execute":
        tool.execute = fail
    else:
        hooks = {
            "preflight": "before_tool_call",
            "permission": "before_tool_execute",
            "result_hook": "after_tool_call",
        }
        return {hooks[stage]: fail}
    return {}
