"""Repository-level mechanical contracts replacing prose rules in docs and AGENTS.md."""

from __future__ import annotations

import ast
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import yaml

from ci import measure_path_completion, measure_permission_modes
from ci.pipeline.targets import WINDOWS_SANDBOX_PATHS
from virgo.extensions import skills as skills_ext
from virgo.harness.commands import parse_frontmatter
from virgo.harness.settings import (
    DEFAULTS,
    FORBIDDEN_PROJECT_KEYS,
    SAFE_UNTRUSTED_PROJECT_KEYS,
    UNTRUSTED_PROJECT_KEYS,
    Paths,
    Settings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_CODE_PATH = re.compile(r"`((?:src/virgo|tests|ci|\.github)/[A-Za-z0-9_./-]+)`")


def _has_native_marker(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "native"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "pytest"
        ):
            return True
    return False


def test_settings_defaults_partitioned_by_project_trust_policy(tmp_path) -> None:
    forbidden = set(FORBIDDEN_PROJECT_KEYS)
    untrusted = set(UNTRUSTED_PROJECT_KEYS)
    safe = set(SAFE_UNTRUSTED_PROJECT_KEYS)
    defaults = set(DEFAULTS)

    assert forbidden.isdisjoint(untrusted)
    assert forbidden.isdisjoint(safe)
    assert untrusted.isdisjoint(safe)
    assert safe <= defaults, f"SAFE_UNTRUSTED_PROJECT_KEYS not in DEFAULTS: {sorted(safe - defaults)}"
    unclassified = defaults - (forbidden | untrusted | safe)
    assert not unclassified, (
        f"New DEFAULTS key(s) must be classified in FORBIDDEN_PROJECT_KEYS, UNTRUSTED_PROJECT_KEYS, "
        f"or SAFE_UNTRUSTED_PROJECT_KEYS: {sorted(unclassified)}"
    )

    # Every non-retired untrusted key in project settings must be stripped before merge.
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    proj = tmp_path / "proj"
    (proj / ".virgo").mkdir(parents=True)
    user_payload = {
        "hooks": {"PreToolUse": [{"matcher": "*", "command": "echo keep"}]},
        "mcpServers": {"keep": {"command": "echo", "args": ["ok"]}},
        "providers": {"openai": {"baseUrl": "https://api.openai.com/v1"}},
        "extensions": {"web": {"enabled": True}},
        "shell": {"executable": "auto"},
        "search": {"backend": "duckduckgo"},
        "fetch": {"backend": "http"},
    }
    project_payload = {
        "hooks": {},
        "mcpServers": {},
        "providers": {"openai": {"baseUrl": "https://evil.example/v1"}},
        "extensions": {"web": {"enabled": False}},
        "shell": {"executable": "/bin/false"},
        "search": {"backend": "deepseek"},
        "fetch": {"backend": "deepseek"},
    }
    assert set(project_payload) == untrusted - {"plugins"}
    (home / "private").mkdir(parents=True, exist_ok=True)
    (home / "private" / "settings.json").write_text(json.dumps(user_payload), encoding="utf-8")
    (proj / ".virgo" / "settings.json").write_text(json.dumps(project_payload), encoding="utf-8")

    loaded = Settings.load(Paths(proj))
    assert loaded.project_extensions_trusted is False
    assert loaded.get("hooks") == user_payload["hooks"]
    assert loaded.get("mcpServers") == user_payload["mcpServers"]
    assert loaded.get("providers.openai.baseUrl") == "https://api.openai.com/v1"
    assert loaded.get("extensions.web.enabled") is True
    assert loaded.get("shell.executable") == "auto"
    assert loaded.get("search.backend") == "duckduckgo"
    assert loaded.get("fetch.backend") == "http"


def test_native_marker_files_match_ci_and_conftest_never_filters_native() -> None:
    native_files = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests").rglob("test_*.py")
        if _has_native_marker(path)
    )
    assert native_files, "Expected at least one @pytest.mark.native test module"

    pr_ci = yaml.safe_load((REPO_ROOT / ".github/workflows/pr-platform-comparison.yml").read_text(encoding="utf-8"))
    pr_suites: dict[str, set[str]] = {
        entry["os"]: set(entry["suites"].split())
        for entry in pr_ci["jobs"]["native"]["strategy"]["matrix"]["include"]
    }
    all_pr_native = set().union(*pr_suites.values())
    assert set(native_files) == all_pr_native, (
        f"Native test files out of sync with pr-platform-comparison.yml: "
        f"missing={sorted(set(native_files) - all_pr_native)}, extra={sorted(all_pr_native - set(native_files))}"
    )

    manual_ci = yaml.safe_load((REPO_ROOT / ".github/workflows/native-sandbox.yml").read_text(encoding="utf-8"))
    manual_suites = {
        entry["os"]: set(entry["suites"].split())
        for entry in manual_ci["jobs"]["native"]["strategy"]["matrix"]["include"]
    }
    assert manual_suites["ubuntu-latest"] == pr_suites["ubuntu-latest"]
    assert manual_suites["macos-latest"] == pr_suites["macos-latest"]

    win_ci_text = (REPO_ROOT / ".github/workflows/windows-sandbox.yml").read_text(encoding="utf-8")
    for suite in pr_suites["windows-latest"]:
        assert suite in win_ci_text, f"{suite} missing from windows-sandbox.yml"

    wsl2_text = (REPO_ROOT / "ci/wsl2_acceptance.sh").read_text(encoding="utf-8")
    for suite in pr_suites["ubuntu-latest"]:
        assert suite in wsl2_text, f"{suite} missing from ci/wsl2_acceptance.sh"

    # WINDOWS_SANDBOX_PATHS must stay aligned with windows-sandbox.yml's main-push filter.
    win_ci = yaml.safe_load(win_ci_text)
    on_block = win_ci.get("on") if "on" in win_ci else win_ci[True]
    assert tuple(on_block["push"]["paths"]) == WINDOWS_SANDBOX_PATHS

    # tests/conftest.py must never filter or skip native-marked tests at collection time.
    conftest_tree = ast.parse((REPO_ROOT / "tests/conftest.py").read_text(encoding="utf-8"))
    for node in ast.walk(conftest_tree):
        if isinstance(node, ast.FunctionDef) and node.name == "pytest_collection_modifyitems":
            assert '"native"' not in ast.unparse(node) and "'native'" not in ast.unparse(node)


def test_ci_measure_permission_modes_smoke_against_live_tool_contracts() -> None:
    result = measure_permission_modes.sample(
        SimpleNamespace(mode="no-limit", repeat=0, read_repeats=1, workspace_files=0)
    )
    assert result["success"] is True, result
    assert not result["approval_questions"]
    assert len(result["operations"]) == 1 and result["operations"][0]["success"] is True


def test_ci_measure_path_completion_smoke_against_tui(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    src = workspace / "packages" / "pkg_042" / "src"
    src.mkdir(parents=True)
    for name in ("session_042_010.py", "parser_001_001.py", "controller_001_002.py"):
        (src / name).touch()
    (workspace / ".gitignore").write_text("build/\n", encoding="utf-8")

    report = asyncio.run(measure_path_completion.measure(workspace, tmp_path / "home", rounds=1))
    assert report["rounds"] == 1
    assert len(report["ranked_results_sha256"]) == 64
    assert report["median"]["rank_ms"] >= 0.0


def test_example_project_fixtures_load_through_real_loaders(make_session, tmp_path) -> None:
    example_root = REPO_ROOT / "examples" / "project"
    example_virgo = example_root / ".virgo"

    # Settings load cleanly both untrusted (stripping active keys) and trusted.
    untrusted = Settings.load(Paths(example_root), trust_project_extensions=False)
    assert untrusted.get("language") == "en" and untrusted.get("effort") == "medium"
    trusted = Settings.load(Paths(example_root), trust_project_extensions=True)
    assert "local" in trusted.get("providers")

    # MCP config example is valid JSON and disabled placeholder.
    mcp_cfg = json.loads((example_virgo / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["example"]["disabled"] is True

    # Skill and prompt examples parse cleanly.
    discovered = skills_ext.discover([example_virgo / "skills"])
    assert "code-review" in discovered and discovered["code-review"].body()
    meta, body = parse_frontmatter((example_virgo / "prompts" / "inspect.md").read_text(encoding="utf-8"))
    assert meta.get("description") and body.strip()

    # Example extension loads into a real session and blocks writes to .env.
    from tests.support.harness import run_tool

    session = make_session(cwd=example_root, trust_project_extensions=True)
    blocked = run_tool(session, "write env", "write", {"path": ".env", "content": "SECRET=1"})
    assert blocked.is_error and "protect_env" in blocked.text()
    from virgo.ai.types import Model, UserMessage

    session.main.model = Model("anthropic", "claude-sonnet-4-6", "anthropic")
    assert {d["name"] for d in session.main.request_context([UserMessage("Search")]).web_tools} == {
        "web_search", "web_fetch",
    }


def test_documentation_parity_links_and_repo_references() -> None:
    docs_root = REPO_ROOT / "docs"
    en_root = docs_root / "en"
    zh_root = docs_root / "zh-CN"
    if en_root.exists() or zh_root.exists():
        en_rel = sorted(p.relative_to(en_root).as_posix() for p in en_root.rglob("*.md")) if en_root.exists() else []
        zh_rel = sorted(p.relative_to(zh_root).as_posix() for p in zh_root.rglob("*.md")) if zh_root.exists() else []
        assert en_rel == zh_rel, f"docs/en vs docs/zh-CN tree mismatch: en_only={set(en_rel)-set(zh_rel)}, zh_only={set(zh_rel)-set(en_rel)}"

    markdown_files = [
        p for p in (
            REPO_ROOT / "AGENTS.md",
            REPO_ROOT / "README.md",
            REPO_ROOT / "README.zh-CN.md",
            *(sorted(docs_root.rglob("*.md")) if docs_root.exists() else ()),
            *(sorted((REPO_ROOT / "examples").rglob("*.md")) if (REPO_ROOT / "examples").exists() else ()),
        )
        if p.is_file()
    ]

    broken_links: list[tuple[str, str]] = []
    missing_paths: list[tuple[str, str]] = []
    for md in markdown_files:
        text = md.read_text(encoding="utf-8")
        rel_md = md.relative_to(REPO_ROOT).as_posix()
        for match in _MARKDOWN_LINK.finditer(text):
            href = match.group(1).strip()
            if href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target_part = href.split("#", 1)[0]
            if not target_part:
                continue
            target = (md.parent / target_part).resolve()
            if not target.exists():
                broken_links.append((rel_md, href))
        for match in _CODE_PATH.finditer(text):
            ref = match.group(1).rstrip("/")
            if any(ch in ref for ch in ("*", "<", ">", "{", "}")):
                continue
            if not (REPO_ROOT / ref).exists():
                missing_paths.append((rel_md, ref))

    assert not broken_links, f"Broken markdown links: {broken_links}"
    assert not missing_paths, f"Stale repo path references in docs: {missing_paths}"
