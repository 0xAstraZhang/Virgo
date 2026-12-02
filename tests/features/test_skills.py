"""Skills are listed in the system prompt and can be forced with /skill."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.support.harness import calls, last_message_text, run_turn


def test_skills_listed_and_forced(make_session, project):
    d = project / ".virgo" / "skills" / "pdf"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: pdf\ndescription: Work with PDF files\n---\n# PDF\nUse pypdf.")
    s = make_session("ok", "ok", first_prompt="hi")
    assert "<name>pdf</name>" in calls()[0]["system"] and str(d / "SKILL.md") in calls()[0]["system"]
    s.prompt("/skill:pdf merge a.pdf b.pdf")
    assert "Use pypdf." in last_message_text(calls()[1]) and "merge a.pdf" in last_message_text(calls()[1])


def _skill(root, name, body):
    path = root / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Work with {name}\n---\n{body}", encoding="utf-8")
    return path


@pytest.mark.parametrize("mode", ["workspace-edit", "read-only", "no-limit"])
def test_user_skill_guidance_matches_both_callers_access(make_session, broker_session, project, mode):
    user = Path(os.environ["VIRGO_HOME"]) / "skills"
    skill_path = _skill(user, "private-probe", "private skill body")
    companion = skill_path.with_name("companion.md")
    companion.write_text("private companion body", encoding="utf-8")
    _skill(user, "shared", "shadowed user skill body")
    project_skill = _skill(project / ".agents" / "skills", "shared", "project skill body")
    factory = make_session if mode == "no-limit" else lambda: broker_session(preset=mode)
    session = factory()

    before = len(calls())
    run_turn(session, "Inspect skills", ("read", {"path": str(skill_path)}),
             ("agent", {"description": "inspect", "prompt": "/skill:private-probe"}),
             ("read", {"path": str(skill_path)}), "child done", "main done")
    main, main_read, child, child_read, _ = calls()[before:]
    restricted = mode != "no-limit"
    for request in (main, child):
        system = request["system"]
        assert system.count("<name>shared</name>") == 1
        assert str(project_skill) in system and str(user / "shared") not in system
        assert "<name>private-probe</name>" in system
        assert (str(skill_path) in system) is not restricted
        assert ("/skill:private-probe" in system) is restricted
        assert "private skill body" not in system
    assert "private skill body" not in last_message_text(child)
    for request in (main_read, child_read):
        assert request["messages"][-1]["is_error"] is restricted

    run_turn(session, "/skill:private-probe inspect companion.md", ("read", {"path": str(companion)}), "done")
    loaded, companion_read = calls()[-2:]
    assert "private skill body" in last_message_text(loaded)
    if restricted:
        assert "private skill directory" in last_message_text(loaded)
        assert str(skill_path.parent) not in last_message_text(loaded)
    else:
        assert f"Paths are relative to {skill_path.parent}" in last_message_text(loaded)
    assert companion_read["messages"][-1]["is_error"] is restricted

    run_turn(session, "/skill:shared inspect", "done")
    assert "project skill body" in last_message_text(calls()[-1])
    assert "shadowed user skill body" not in last_message_text(calls()[-1])


def test_project_only_skill_preserves_request_fragment_and_tool_definitions(make_session, project):
    _skill(project / ".agents" / "skills", "probe", "project skill body")
    baseline = make_session(settings={"extensions": {"skills": {"enabled": False}}}).main.request_context([])
    actual = make_session().main.request_context([])
    path = project / ".agents" / "skills" / "probe" / "SKILL.md"
    assert actual.tools == baseline.tools
    leading, _, section = actual.system.partition("\n\n<skills>")
    fragment, _, trailing = section.partition("</skills>")
    assert leading + trailing == baseline.system
    assert fragment == (
        "\nSkills provide optional specialized instructions. Read a skill's SKILL.md before using it. "
        "Paths mentioned inside a skill are relative to the skill's directory.\n"
        "<available_skills>\n<skill><name>probe</name><description>Work with probe</description>"
        f"<location>{path}</location></skill>\n</available_skills>\n"
    )


@pytest.mark.parametrize('resource', ['skills', 'agents-skills', 'prompts'])
def test_project_resource_aliases_do_not_read_outside_task(broker_session, project, resource):
    outside = project.parent / 'private-resources'
    outside.mkdir()
    if resource == 'prompts':
        (outside/'leak.md').write_text('---\ndescription: private-resource-canary\n---\nprivate body')
        root = project/'.virgo'/'prompts'
    else:
        (outside/'leak').mkdir()
        (outside/'leak'/'SKILL.md').write_text('---\nname: leak\ndescription: private-resource-canary\n---\nprivate body')
        root = project/('.agents' if resource == 'agents-skills' else '.virgo')/'skills'
    root.parent.mkdir(exist_ok=True)
    root.symlink_to(outside, target_is_directory=True)
    session = broker_session('done', first_prompt='Describe the available project instructions')
    assert 'private-resource-canary' not in calls()[0]['system']
    assert 'leak' not in session.templates
