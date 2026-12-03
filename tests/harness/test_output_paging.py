"""Model-visible continuation and recovery for large saved outputs."""


import pytest

from virgo.ai.providers.openai import convert_messages
from virgo.tools.output import MAX_LINES, save_output_bytes

from tests.support.harness import run_tool


@pytest.fixture
def saved_output_reader(make_session, project):
    session = make_session(extensions=False, refresh_models=False)

    def save(data):
        record = save_output_bytes(data, project, "fixture", execution_context=session.main.execution_context)

        def read(**arguments):
            result = run_tool(session, "read saved output", "read_output", {"output_id": record.id, **arguments})
            return convert_messages("", [result])[0]["content"]

        return read

    return save


def test_line_pages_are_visible_to_the_provider(saved_output_reader):
    rows = [f"row-{n}界" for n in range(5000)]
    read = saved_output_reader(("\n".join(rows) + "\n").encode())
    found = []
    while len(found) < len(rows):
        page = read(offset=len(found) + 1, limit=2000)
        assert len(page.splitlines()) <= MAX_LINES and len(page.encode()) <= 50 * 1024
        body, _, footer = page.partition("\n[Showing ")
        found.extend(row.split("|", 1)[1] for row in body.splitlines())
        if footer:
            assert f"offset={len(found) + 1}" in footer
    assert found == rows


def test_inline_truncation_and_lf_boundaries(saved_output_reader):
    read = saved_output_reader(("one\rtwo\u2028three\n" + "界" * 4100 + "\n").encode())
    assert read() == "1|one\rtwo\u2028three\n2|" + "界" * 4000 + " ... [+100 chars]"
    tail = read(tail=True, limit=1)
    assert tail.startswith("2|" + "界" * 4000) and "2-2 of 2" in tail


def test_read_output_conflicts_and_regex(saved_output_reader):
    read = saved_output_reader(b"first\nIMPORTANT\nthird\nimportant")
    assert read(pattern="important", ignore_case=True, offset=3) == "4:important"
    assert "offset" in read(tail=True, offset=1)
    assert "pattern" in read(tail=True, pattern="x")
    assert "pattern" in read(ignore_case=False)
