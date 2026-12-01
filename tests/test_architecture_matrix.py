"""Architecture dependency matrix gates.

Enforces two structural invariants across ``src/virgo``:
1. Macro strict lower-triangular layering (unidirectional DAG across package
   layers, including function-local imports, with zero package or module
   runtime cycles).
2. Block-diagonal peer independence across sibling extensions, built-in
   tool families, execution leaf components, and AI provider families, plus
   explicit cross-boundary interfaces.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "virgo"

# Strict layer hierarchy (lower rank must never import higher rank).
PACKAGE_LAYERS: dict[str, int] = {
    # Layer 0: pure leaf foundations
    "virgo": 0,
    "virgo._gitignore": 0,
    "virgo._win32": 0,
    "virgo.paths": 0,
    "virgo.i18n": 0,
    "virgo.diagnostics": 0,
    "virgo.execution_policy": 0,
    # Layer 1: execution contracts/processes & core LLM/agent abstractions
    "virgo.execution_types": 1,
    "virgo.process": 1,
    "virgo.ai": 1,
    "virgo.agent": 1,
    # Layer 2a: diagonal execution leaf components
    "virgo.file_access": 2,
    "virgo.output_store": 2,
    "virgo.sandbox": 2,
    # Layer 2b: execution composition facade & built-in tools
    "virgo.execution": 3,
    "virgo.tools": 3,
    # Layer 3: session harness
    "virgo.harness": 4,
    # Layer 4: transactional extensions
    "virgo.extensions": 5,
    # Layer 5: terminal presentation & entry points
    "virgo.cli": 6,
    "virgo.__main__": 6,
}


@pytest.fixture(scope="module")
def modules() -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules[".".join(parts)] = path
    return modules


def _resolve_relative(cur_mod: str, cur_path: Path, module_name: str | None, level: int) -> str:
    parts = cur_mod.split(".")
    if cur_path.name != "__init__.py":
        parts = parts[:-1]
    if level > 1:
        parts = parts[: -(level - 1)]
    if module_name:
        parts.extend(module_name.split("."))
    return ".".join(parts)


def _top_package(mod: str) -> str:
    return ".".join(mod.split(".", 2)[:2])


def _imports(node, kind="TOP"):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node, kind
    elif isinstance(node, ast.If):
        body_kind = "TC" if "TYPE_CHECKING" in ast.unparse(node.test) else kind
        for child in node.body:
            yield from _imports(child, body_kind)
        for child in node.orelse:
            yield from _imports(child, kind)
    elif not isinstance(node, ast.expr):  # Python expressions cannot contain import statements.
        if kind == "TOP" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "LOCAL"
        for child in ast.iter_child_nodes(node):
            yield from _imports(child, kind)


@pytest.fixture(scope="module")
def edges(modules: dict[str, Path]) -> dict[tuple[str, str], set[str]]:
    edges = defaultdict(set)
    for src, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node, kind in _imports(tree):
            if isinstance(node, ast.ImportFrom):
                base = (_resolve_relative(src, path, node.module, node.level)
                        if node.level else node.module or "")
                targets = (f"{base}.{alias.name}" for alias in node.names)
            else:
                targets = (alias.name for alias in node.names)
            for dst in targets:
                while dst and dst not in modules:
                    dst = dst.rpartition(".")[0]
                if dst and dst != src:
                    edges[src, dst].add(kind)
    return edges


@pytest.fixture(scope="module")
def runtime_edges(edges):
    return {edge for edge, kinds in edges.items() if kinds & {"TOP", "LOCAL"}}


@pytest.fixture(scope="module")
def package_edges(runtime_edges):
    pairs = {(_top_package(src), _top_package(dst)) for src, dst in runtime_edges}
    return {(src, dst) for src, dst in pairs if src != dst}


def _postorder(root, graph, seen):
    stack = [(root, False)]
    while stack:
        node, finished = stack.pop()
        if finished:
            yield node
        elif node not in seen:
            seen.add(node)
            stack.append((node, True))
            stack.extend((child, False) for child in graph.get(node, ()))


def _check_acyclic(edges, subject):
    # Kosaraju's two traversals group every mutually reachable module.
    forward, reverse = defaultdict(list), defaultdict(list)
    for src, dst in edges:
        forward[src].append(dst)
        reverse[dst].append(src)
    seen = set()
    order = [node for root in forward for node in _postorder(root, forward, seen)]
    seen.clear()
    groups = []
    for root in reversed(order):
        group = tuple(sorted(_postorder(root, reverse, seen)))
        if len(group) > 1:
            groups.append(group)
    assert not groups, f"{subject} cycles detected: {sorted(groups)}"


def test_cycle_diagnostic_lists_all_groups_and_excludes_acyclic_neighbors():
    edges = {("a", "b"), ("b", "a"), ("b", "e"), ("e", "a"),
             ("c", "d"), ("d", "c"), ("b", "c"), ("a", "leaf")}
    with pytest.raises(AssertionError) as failure:
        test_module_runtime_graph_is_acyclic(edges)
    assert "Module runtime cycles detected: [('a', 'b', 'e'), ('c', 'd')]" in str(failure.value)


def test_every_package_has_assigned_layer(modules) -> None:
    missing = {_top_package(mod) for mod in modules} - PACKAGE_LAYERS.keys()
    assert not missing, f"Unlayered packages found: {sorted(missing)}"


def test_package_runtime_graph_is_acyclic(package_edges) -> None:
    _check_acyclic(package_edges, "Package runtime")


def test_module_runtime_graph_is_acyclic(runtime_edges) -> None:
    _check_acyclic(runtime_edges, "Module runtime")


def test_module_all_imports_graph_is_acyclic(edges) -> None:
    _check_acyclic(edges, "Module all-import (including TYPE_CHECKING)")


def test_package_layer_hierarchy_is_lower_triangular(package_edges) -> None:
    upward = {(src, dst) for src, dst in package_edges if PACKAGE_LAYERS[dst] > PACKAGE_LAYERS[src]}
    assert not upward, f"Upward layer imports detected: {sorted(upward)}"


def test_leaf_packages_have_no_type_checking_upward_imports(edges) -> None:
    upward = {(src, dst) for (src, dst), kinds in edges.items()
              if "TC" in kinds and PACKAGE_LAYERS[_top_package(src)] == 0 < PACKAGE_LAYERS[_top_package(dst)]}
    assert not upward, f"Leaf TYPE_CHECKING upward imports detected: {sorted(upward)}"


def _peer_group(mod: str):
    """Return (group, family) for modules with a peer-independence constraint."""
    package = _top_package(mod)
    if package == "virgo.extensions":
        parts = mod.split(".")
        return ("integration", tuple(parts[:3])) if len(parts) >= 3 else None
    if package in {"virgo.file_access", "virgo.output_store", "virgo.sandbox"}:
        return "execution", package
    tools = {"fs": "fs", "file_changes": "fs", "web": "web", "web_fetch": "web_fetch",
             "shell": "shell", "shell_env": "shell", "shell_diagnostics": "shell", "bash": "shell"}
    providers = {"anthropic": "anthropic", "faux": "faux",
                 "codex": "openai", "openai": "openai", "responses": "openai"}
    if package == "virgo.tools":
        parts = mod.split(".")
        if len(parts) >= 3 and parts[2] in tools:
            return "tools", tools[parts[2]]
    parent, _, name = mod.rpartition(".")
    if parent == "virgo.ai.providers" and name in providers:
        return "providers", providers[name]
    return None


def test_peer_diagonal_blocks_are_mutually_independent(runtime_edges) -> None:
    for src, dst in runtime_edges:
        first, second = _peer_group(src), _peer_group(dst)
        if first and second and first[0] == second[0]:
            assert first == second, f"Cross-{first[0]} dependency: {src} -> {dst}"


def _forbidden_literals(rel):
    """Literal-based contracts also apply to dynamically assembled calls and messages."""
    if rel == "extensions/todo.py":
        yield 'getattr(first, "kind", None) != "summary"'
    if rel == "agent/loop.py":
        yield from ('"execution_unavailable"', '"resource_denied"', '"high_risk_denied"', '"harness.agent.')
    if rel.startswith("harness/"):
        services = ["web", "subagents"]
        if rel == "harness/shell_commands.py":
            services.append("jobs")
            yield from ('"background_capability_changed"', "'background_capability_changed'")
        if rel == "harness/execution.py":
            yield from ('"job_input"', "'job_input'")
        if rel == "harness/jobs.py":
            services.append("shell")
        for service in services:
            yield f'services["{service}"]'
            yield f'services.get("{service}")'
        yield from ('sandbox, "_result"', "sandbox._result", "agent._emit")
        if rel != "harness/store.py":
            yield from ("bound._lock", "store._lock", "failure_signals")
        if rel != "harness/session.py":
            yield from (
                "session._lock", "session._tool_groups", "session._tool_version", "session._permission_boundary",
                "session._catalog_refresh_done", "session._catalog_stop", "session._catalog_revisions",
            )
    if rel in {"harness/runtime.py", "harness/compaction.py"}:
        yield from ('"search_unsupported"', '"fetch_unsupported"', "web_fallbacks")
    if rel in {"harness/runtime.py", "harness/recovery.py", "extensions/background.py"}:
        yield from ('"diagnostic_get"', "'diagnostic_get'")
    if rel.startswith("cli/"):
        yield from (".bus.emit(", ".bus.on(", 'services["execution"]', 'services.get("execution")')


def _forbidden_nodes(rel, tree):
    if rel.startswith("extensions/"):
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in {"runtime", "rt", "session"} and node.attr.startswith("_"):
                    yield node
                if node.value.id == "api" and node.attr == "session":
                    yield node
            if isinstance(node, ast.ImportFrom) and node.module:
                if "ai.providers" in node.module or (node.level and "providers.web" in node.module):
                    yield node

    if rel.startswith("harness/") and rel != "harness/store.py":
        standalone = rel in {
            "harness/contracts.py", "harness/ui.py", "harness/tool_registry.py",
            "harness/model_registry.py", "harness/compaction_records.py",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_lock":
                if not (isinstance(node.value, ast.Name) and node.value.id == "self"):
                    yield node
            if standalone and isinstance(node, ast.ImportFrom) and node.level == 1:
                yield node

    if rel.startswith("cli/"):
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if node.attr == "wakeups":
                    yield node
                if node.attr == "signal" and isinstance(node.value, ast.Attribute) and node.value.attr == "agent":
                    yield node
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute) and target.attr == "ui"
                        and isinstance(target.value, ast.Name) and target.value.id in {"session", "previous", "candidate"}
                    ):
                        yield target


def test_no_implicit_cross_boundary_intrusions() -> None:
    found = set()
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        src = path.read_text(encoding="utf-8")
        found.update(f"{rel}:{token}" for token in _forbidden_literals(rel) if token in src)
        tree = ast.parse(src, filename=str(path))
        found.update(f"{rel}:{ast.unparse(node)}" for node in _forbidden_nodes(rel, tree))
    assert not found, f"Implicit cross-boundary intrusions detected: {sorted(found)}"
