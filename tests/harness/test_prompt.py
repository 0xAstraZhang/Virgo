"""Check the actual request surface without freezing the wording of the base prompt."""

from __future__ import annotations

import json
import platform
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from virgo.ai.providers import faux
from virgo.execution_policy import default_user_readable_paths
from virgo.harness import prompt
from virgo.harness.session import Runtime

from tests.support.harness import RecordingUI

MAIN_TOOLS = {
    "read", "write", "edit", "glob", "grep", "web_search", "web_fetch",
    "agent", "bash", "job_output", "job_kill", "job_list",
}


def test_default_request_keeps_tool_definitions_without_duplicate_or_empty_sections(make_session):
    seen = []

    def respond(context):
        seen.append(context)
        return faux.reply("done")

    session = make_session(respond, respond, first_prompt="first")
    session.prompt("second")
    first, second = seen
    shell = session.services["shell"].current
    assert shell is not None
    assert {t.name for t in first.tools} == MAIN_TOOLS - {"bash"} | {shell.tool_name}
    assert all(t.description and t.parameters["type"] == "object" for t in first.tools)
    assert first.system == second.system
    assert [asdict(t) for t in first.tools] == [asdict(t) for t in second.tools]
    for tag in ("tools", "asking", "memory", "skills", "workflows"):
        assert f"<{tag}>" not in first.system
    assert str(session.cwd) in first.system and "<environment>" in first.system


def test_switching_ui_language_preserves_main_and_child_model_requests(broker_session):
    session = broker_session(preset="read-only")
    child = session.create_runtime("worker", "subagent", parent=session.main)
    try:
        before = [rt.request_context([]) for rt in (session.main, child)]
        assert "Only your final answer" not in before[1].system
        session.set_language("zh-CN", persist=False)
        assert session.ui.t("features.ask_user.recommended") == "（推荐）"
        for rt, original in zip((session.main, child), before, strict=True):
            current = rt.request_context([])
            assert current.tools == original.tools
            assert current.system == original.system
    finally:
        session.release_runtime(child)


def test_chinese_ui_preserves_file_data_and_returns_english_errors(make_session, project):
    (project / "报告.txt").write_text("你好", encoding="utf-8")
    make_session(faux.reply(tools=[("read", {}), ("read", {"path": "缺失.txt"}), ("read", {"path": "报告.txt"})]),
                 "完成", settings={"language": "zh-CN"}, first_prompt="读取文件")
    results = [m["content"][0]["text"] for m in faux.CALLS["test"][-1]["messages"] if m["role"] == "toolResult"]
    invalid, missing, read = results
    assert invalid.startswith("Invalid arguments:") and "path" in invalid
    assert missing.startswith("File not found: 缺失.txt")
    assert read == "1|你好"


def test_session_read_grant_keeps_mode_defaults_in_request_prefix(broker_session, project):
    approved = project.parent / "outside-approved.txt"
    sibling = project.parent / "outside-sibling.txt"
    content = "approved text\n"
    approved.write_bytes(content.encode())
    sibling.write_text("unapproved sibling content")
    ui = RecordingUI(["y", "n"])
    session = broker_session(preset="workspace-edit", ui=ui)
    read = faux.reply(tools=[("read", {"path": str(approved)})])
    replies = iter([read, faux.reply("done"), read,
                    faux.reply(tools=[("read", {"path": str(sibling)})]), faux.reply("done")])
    requests = []

    def respond(context):
        requests.append(context)
        return next(replies)

    faux.handler("test", respond)
    session.prompt("Read the external file")
    user_dir = session.paths.user.resolve()
    (user_dir / "skills").mkdir()
    session.prompt("Read it again, then read its sibling")

    first, after_read, _, after_reread, after_decline = requests
    for request in (after_read, after_reread):
        result = request.messages[-1]
        assert not result.is_error and result.text() == "1|approved text"
    denied = after_decline.messages[-1]
    assert denied.is_error and denied.details["boundary"]["reason"] == "user_declined"
    assert "unapproved sibling content" not in denied.text()
    assert len(ui.questions) == 2
    assert f"Read access: {approved.resolve()}" in ui.questions[0].splitlines()
    assert f"Read access: {sibling.resolve()}" in ui.questions[1].splitlines()

    assert all(request.system == first.system for request in requests)
    tool_schemas = {json.dumps([asdict(tool) for tool in request.tools]) for request in requests}
    assert len(tool_schemas) == 1
    boundary = after_read.system.split("<execution_boundary>")[1].split("</execution_boundary>")[0]
    descriptor, guidance = boundary.split("\n", 1)
    facts = json.loads(descriptor)
    assert "effective" not in facts and "requested" not in facts
    assert facts["mode"] == "workspace-edit"
    session_scratch = str(session.session_scratch_dir(session.store))
    assert f"Session directory: {session_scratch}" in after_read.system
    assert set(session.main.execution_context.resources.read_paths) == {
        str(project.resolve()), session_scratch, *map(str, default_user_readable_paths(user_dir)),
    }
    assert facts["mode_defaults"]["read_paths"] == [
        str(project.resolve()), session_scratch, f"{user_dir} (non-private)",
    ]
    assert set(facts["mode_defaults"]["write_paths"]) == {str(project.resolve()), session_scratch}
    assert "mode defaults before user grants" in guidance
    assert "File tools check access for each call and return data after any required approval" in guidance


@pytest.mark.parametrize("preset", ["workspace-edit", "read-only"])
@pytest.mark.parametrize("backend", ["seatbelt", "bubblewrap", "windows-appcontainer"])
def test_sandbox_temp_guidance_in_request_prefix(broker_session, monkeypatch, preset, backend):
    session = broker_session(preset=preset)
    runtime = session.main
    windows = backend == "windows-appcontainer"
    monkeypatch.setattr("virgo.execution_policy.is_native_windows", lambda: windows)
    monkeypatch.setattr(type(runtime.execution_context.executor), "backend", property(lambda _self: backend))

    first = runtime.request_context([])
    second = runtime.request_context([])
    assert (first.system, first.tools) == (second.system, second.tools)
    boundary = first.system.split("<execution_boundary>")[1].split("</execution_boundary>")[0]
    descriptor, guidance = boundary.split("\n", 1)
    assert json.loads(descriptor)["mode"] == preset
    session_scratch = str(session.session_scratch_dir(session.store))
    assert f"Session directory: {session_scratch}" in first.system
    assert session_scratch in guidance and "persisted with this session" in guidance
    assert "$TMPDIR" in guidance and "removed when the command finishes" in guidance
    if preset == "read-only":
        assert "The workspace is read-only." in guidance
        assert "even when using unsandboxed=true" in guidance
        assert "writable workspace" not in guidance
    else:
        assert "Write project files in the workspace." in guidance
        assert "non-project downloads" in guidance
    if windows:
        assert "$env:TMPDIR" in guidance
        assert "$env:TEMP" in guidance and "%TEMP%" in guidance and "session-scoped" in guidance
        assert "outside write_paths" in guidance
        # The actual scratch path can start with /tmp when simulating Windows on POSIX.
        assert "/tmp" not in guidance.replace(session_scratch, "")
    else:
        assert "/tmp is read-only by default" in guidance
        assert "do not write to /tmp" in guidance
        assert "outside write_paths" in guidance
        assert "%TEMP%" not in guidance


def test_no_limit_boundary_omits_sandbox_temp_guidance(broker_session):
    session = broker_session(preset="no-limit")
    system = session.main.request_context([]).system
    session_scratch = str(session.session_scratch_dir(session.store))
    assert f"Session directory: {session_scratch}" in system
    boundary = system.split("<execution_boundary>")[1].split("</execution_boundary>")[0]
    assert "Host" in boundary and session_scratch in boundary
    boundary_without_scratch = boundary.replace(session_scratch, "")
    for claim in (
        "/tmp", "TMPDIR", "%TEMP%", "$env:TEMP", "when the command finishes",
        "Mach/XPC", "bubblewrap", "127.0.0.1", "AppContainer",
    ):
        assert claim not in boundary_without_scratch


@pytest.mark.parametrize("backend", ["seatbelt", "bubblewrap", "windows-appcontainer"])
def test_sandbox_backend_service_guidance_in_request_prefix(broker_session, monkeypatch, backend):
    session = broker_session(preset="workspace-edit")
    runtime = session.main
    monkeypatch.setattr("virgo.execution_policy.is_native_windows", lambda: backend == "windows-appcontainer")
    monkeypatch.setattr(type(runtime.execution_context.executor), "backend", property(lambda _self: backend))

    boundary = runtime.request_context([]).system.split("<execution_boundary>")[1].split("</execution_boundary>")[0]
    _, guidance = boundary.split("\n", 1)
    session_scratch = str(session.session_scratch_dir(session.store))
    guidance_without_scratch = guidance.replace(session_scratch, "")
    if backend == "seatbelt":
        assert "Mach/XPC" in guidance and "mdls" in guidance and "Keychain" in guidance
        assert "local files directly" in guidance
        assert "/run" not in guidance_without_scratch and "127.0.0.1" not in guidance_without_scratch
    elif backend == "bubblewrap":
        assert "/run" in guidance and "D-Bus" in guidance and "systemd" in guidance and "docker.sock" in guidance
        assert "Mach/XPC" not in guidance_without_scratch and "127.0.0.1" not in guidance_without_scratch
    else:
        assert "AppContainer" in guidance and "127.0.0.1" in guidance and "[::1]" in guidance
        assert "user-profile" in guidance
        assert (
            "/tmp" not in guidance_without_scratch
            and "/run" not in guidance_without_scratch
            and "Mach/XPC" not in guidance_without_scratch
        )


@pytest.mark.parametrize(("preset", "expects_network_hint"), [("read-only", True), ("workspace-edit", False)])
def test_sandbox_unsandboxed_guidance_follows_mode_network_default(
    broker_session, preset, expects_network_hint
):
    session = broker_session(preset=preset, ui=RecordingUI([]))
    system = session.main.request_context([]).system
    boundary = system.split("<execution_boundary>")[1].split("</execution_boundary>")[0]
    descriptor, guidance = boundary.split("\n", 1)
    assert json.loads(descriptor)["mode_defaults"]["network_allowed"] is (not expects_network_hint)
    assert "pass unsandboxed=true" in guidance
    assert ("or network access" in guidance) is expects_network_hint
    assert "web_search, web_fetch" in system and "over shell commands" in system


@pytest.mark.parametrize("ui_language", ["en", "zh-CN"])
def test_response_language_follows_user_message_in_each_ui_locale(make_session, ui_language):
    make_session("ok", settings={"language": ui_language}, first_prompt="¿Qué hace este proyecto?")
    request = faux.CALLS["test"][-1]
    language = request["system"].split("<language>")[1].split("</language>")[0]
    assert "language of the user's message" in language


def test_user_system_and_project_context_survive_for_their_roles(make_session, project, tmp_path):
    user = tmp_path / "home"
    config = project / ".virgo"
    config.mkdir()
    (user / "SYSTEM.md").write_text("user identity", encoding="utf-8")
    (config / "SYSTEM.md").write_text("project identity", encoding="utf-8")
    (user / "APPEND_SYSTEM.md").write_text("user appendix", encoding="utf-8")
    (config / "APPEND_SYSTEM.md").write_text("project appendix", encoding="utf-8")
    (user / "AGENTS.md").write_text("user context", encoding="utf-8")
    (project / "AGENTS.md").write_text("project context", encoding="utf-8")
    session = make_session()
    for role in ("main", "subagent", "custom"):
        runtime = session.main if role == "main" else Runtime(session, role, role)
        context = runtime.request_context([])
        assert ("project identity" in context.system) == (role == "main")
        assert "user identity" not in context.system and "user appendix" not in context.system
        for text in ("project appendix", "user context", "project context"):
            assert text in context.system
        if role != "main":
            assert not {"agent", "ask_user", "memory", "team_spawn"} & {t.name for t in context.tools}


@pytest.mark.parametrize("relative_path,linked_part", [
    ("AGENTS.md", "AGENTS.md"),
    ("CLAUDE.md", "CLAUDE.md"),
    (".virgo/SYSTEM.md", ".virgo/SYSTEM.md"),
    (".virgo/APPEND_SYSTEM.md", ".virgo/APPEND_SYSTEM.md"),
    (".virgo/SYSTEM.md", ".virgo"),
])
def test_host_project_prompt_links_at_startup_and_rebuild(
    make_session, project, tmp_path, monkeypatch, relative_path, linked_part,
):
    candidate = project / relative_path
    instructions = candidate.name in prompt.CONTEXT_FILES
    user_file = tmp_path / "home" / ("AGENTS.md" if instructions else candidate.name)
    candidate.parent.mkdir(exist_ok=True)
    candidate.write_text("project prompt marker", encoding="utf-8")
    user_file.write_text("user prompt marker", encoding="utf-8")
    fallback = project / "CLAUDE.md" if candidate.name == "AGENTS.md" else None
    if fallback:
        fallback.write_text("secondary project marker", encoding="utf-8")
    # Supply link metadata without requiring Windows symlink privileges.
    links = {project / linked_part, user_file}
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: path in links or is_symlink(path))
    reads = Counter()
    original_open = Path.open

    def record_open(path, *args, **kwargs):
        if path in (candidate, user_file, fallback):
            reads[path] += 1
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record_open)
    session = make_session(settings={"execution": {"mode": "no-limit"}})

    def check_context(*, linked):
        show_user = instructions or linked
        system = session.main.request_context([]).system
        assert reads[candidate] == int(not linked)
        assert reads[user_file] == int(show_user)
        assert ("project prompt marker" in system) == (not linked)
        assert ("user prompt marker" in system) == show_user
        if fallback:
            assert reads[fallback] == int(linked)
            assert ("secondary project marker" in system) == linked

    check_context(linked=True)
    for linked in (False, True):
        if linked:
            links.add(project / linked_part)
        else:
            links.remove(project / linked_part)
        reads.clear()
        session.main.rebuild_system()
        check_context(linked=linked)


def test_permission_switch_updates_requests_and_restores_the_original_prefix(broker_session):
    session = broker_session()
    sandbox = session.services["execution"]
    original_mode = sandbox.mode_for(session.main)
    original = session.main.request_context([])
    sandbox.select_mode("read-only")
    restricted = session.main.request_context([])
    assert restricted.tools == original.tools
    restricted_boundary = json.loads(restricted.system.split("<execution_boundary>")[1].split("\n", 1)[0])
    assert str(session.cwd) not in restricted_boundary["mode_defaults"]["write_paths"]
    sandbox.select_mode(original_mode.id)
    restored = session.main.request_context([])
    restored_boundary = json.loads(restored.system.split("<execution_boundary>")[1].split("\n", 1)[0])
    assert str(session.cwd) in restored_boundary["mode_defaults"]["write_paths"]
    assert restored.tools == original.tools


@pytest.mark.parametrize(("system", "expected"), [("win32", "x86"), ("linux", "i686"), ("darwin", "arm64")])
def test_environment_reports_process_architecture(make_session, monkeypatch, system, expected):
    monkeypatch.setattr(prompt, "sys", SimpleNamespace(platform=system))
    monkeypatch.setattr(prompt, "sysconfig", SimpleNamespace(
        get_platform=lambda: "win32", get_config_var=lambda name: "i686-linux-gnu",
    ))
    monkeypatch.setattr(prompt.platform, "machine", lambda: "arm64")
    context = make_session().main.request_context([])
    assert f"Platform: {platform.system()} {platform.release()} (process arch: {expected})" in context.system.splitlines()


def test_environment_includes_git_branch_and_bounded_top_level_entries(broker_session, project):
    git_dir = project / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/feat/info-gathering\n", encoding="utf-8")
    (project / ".gitignore").write_text("ignored_dir/\n*.tmp\n", encoding="utf-8")
    (project / "src").mkdir()
    (project / "ignored_dir").mkdir()
    (project / "node_modules").mkdir()
    (project / "README.md").write_text("hi\n", encoding="utf-8")
    (project / "scratch.tmp").write_text("skip\n", encoding="utf-8")

    session = broker_session(preset="workspace-edit")
    env = session.main.request_context([]).system.split("<environment>")[1].split("</environment>")[0]
    assert "Git branch: feat/info-gathering" in env
    assert "Top-level entries: src/, .gitignore, README.md" in env
    assert "ignored_dir" not in env
    assert "node_modules" not in env
    assert "scratch.tmp" not in env


def test_environment_git_detached_head_and_sandboxed_external_worktree_fail_closed(broker_session, project, tmp_path):
    # Detached HEAD inside workspace is reported concisely.
    git_dir = project / ".git"
    git_dir.mkdir()
    sha = "a1b2c3d4e5f6" + "0" * 28
    (git_dir / "HEAD").write_text(f"{sha}\n", encoding="utf-8")
    env = broker_session(preset="workspace-edit").main.request_context([]).system
    assert "Git branch: detached at a1b2c3d4e5f6" in env

    # External worktree gitdir outside workspace must not be read under sandboxed policy.
    external_git = tmp_path / "external-gitdir"
    external_git.mkdir()
    (external_git / "HEAD").write_text("ref: refs/heads/secret-branch\n", encoding="utf-8")
    (git_dir / "HEAD").unlink()
    git_dir.rmdir()
    (project / ".git").write_text(f"gitdir: {external_git}\n", encoding="utf-8")

    sandbox_env = broker_session(preset="workspace-edit").main.request_context([]).system
    assert "secret-branch" not in sandbox_env
    host_env = broker_session(preset="no-limit").main.request_context([]).system
    assert "Git branch: secret-branch" in host_env


def test_environment_caps_top_level_entries_and_hides_denied_paths(broker_session, project):
    from virgo.harness.prompt import _workspace_entries

    from tests.support.execution import file_policy

    for idx in range(35):
        (project / f"file_{idx:02d}.txt").write_text("x", encoding="utf-8")
    env = broker_session(preset="workspace-edit").main.request_context([]).system.split("<environment>")[1].split(
        "</environment>"
    )[0]
    assert "(+5 more)" in env

    private_dir = project / "private_vault"
    private_dir.mkdir()
    (private_dir / "secret.json").write_text("{}", encoding="utf-8")
    policy = file_policy(project, private_paths=(private_dir,))
    entries = _workspace_entries(project, project.resolve(), policy)
    assert entries is not None and "private_vault" not in entries


def test_environment_hides_enclosed_private_virgo_dir_on_posix(make_session, tmp_path, monkeypatch):
    import os

    if os.name != "posix":
        pytest.skip("POSIX $HOME workspace")
    fake_home = tmp_path / "home-ws"
    fake_home.mkdir()
    virgo_dir = fake_home / ".virgo"
    (virgo_dir / "private").mkdir(parents=True, mode=0o700)
    (virgo_dir / "private" / "auth.json").write_text("{}", encoding="utf-8")
    (virgo_dir / "notes.txt").write_text("x", encoding="utf-8")

    monkeypatch.setenv("VIRGO_HOME", str(virgo_dir))
    session = make_session(
        cwd=virgo_dir,
        home=virgo_dir,
        settings={"execution": {"mode": "workspace-edit"}},
        extensions=False,
        refresh_models=False,
    )
    try:
        env = session.main.request_context([]).system.split("<environment>")[1].split("</environment>")[0]
        top_line = next(line for line in env.splitlines() if line.startswith("Top-level entries:"))
        assert "private/" not in top_line
        assert "notes.txt" in top_line
    finally:
        session.shutdown()


def test_invalid_utf8_prompts_and_system_md_warn_without_crashing(make_session, project):
    """Invalid UTF-8 in .virgo/prompts/*.md or SYSTEM.md warns and skips cleanly."""
    prompts = project / ".virgo" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "broken.md").write_bytes(b"\xff\xfe invalid utf8")
    (prompts / "good.md").write_text("Valid prompt body", encoding="utf-8")
    (project / ".virgo" / "SYSTEM.md").write_bytes(b"\x80\x81 bad system")

    ui = RecordingUI()
    session = make_session(ui=ui, extensions=False, refresh_models=False)
    try:
        assert "good" in session.templates
        assert "broken" not in session.templates
        assert any("invalid UTF-8" in line for line in ui.lines)
    finally:
        session.shutdown()
