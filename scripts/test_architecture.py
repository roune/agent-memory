#!/usr/bin/env python3
"""Architecture guardrails for the scripts/agent_memory/ package.

Enforces docs/cli-refactor-plan.md:
- Strict acyclic layer graph (no upward imports, no circular dependencies).
- Standard library + local repo modules only (no third-party packages in CLI).
- No monolith regression: __init__.py stays a pure facade (zero def/class),
  and every submodule stays focused and bounded in size.
"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PKG = SCRIPTS / "agent_memory"

# Lower layers may never import higher layers.
LAYERS = {
    "agent_memory.runtime": 1,
    "agent_memory.repo": 1,
    "agent_memory.delivery": 2,
    "agent_memory.inbox": 2,
    "agent_memory.git_history": 3,
    "agent_memory.approval": 3,
    "agent_memory.session_capture": 3,
    "agent_memory.hooks": 3,
    "agent_memory.hooks.git": 3,
    "agent_memory.hooks.editors": 3,
    "agent_memory.review_ui": 4,
    "agent_memory.review_ui.view": 4,
    "agent_memory.review_ui.bundle": 4,
    "agent_memory.review_ui.render": 4,
    "agent_memory.review_ui.server": 4,
    "agent_memory.commands": 4,
    "agent_memory.commands.land": 4,
    "agent_memory.commands.routing": 4,
    "agent_memory.commands.misc": 4,
    "agent_memory.commands.login": 4,
    "agent_memory.commands.doctor": 4,
    "agent_memory.commands.triage": 4,
    "agent_memory.cli": 4,
}

# Allowed same-layer edges (kept explicit so the graph stays a DAG).
ALLOWED_SAME_LAYER = {
    ("agent_memory.repo", "agent_memory.runtime"),
    ("agent_memory.approval", "agent_memory.git_history"),
    ("agent_memory.session_capture", "agent_memory.git_history"),
    ("agent_memory.session_capture", "agent_memory.approval"),
    ("agent_memory.hooks", "agent_memory.hooks.git"),
    ("agent_memory.hooks", "agent_memory.hooks.editors"),
    ("agent_memory.hooks.editors", "agent_memory.hooks.git"),
    ("agent_memory.review_ui", "agent_memory.review_ui.view"),
    ("agent_memory.review_ui", "agent_memory.review_ui.bundle"),
    ("agent_memory.review_ui", "agent_memory.review_ui.render"),
    ("agent_memory.review_ui", "agent_memory.review_ui.server"),
    ("agent_memory.review_ui.render", "agent_memory.review_ui.view"),
    ("agent_memory.review_ui.render", "agent_memory.review_ui.bundle"),
    ("agent_memory.review_ui.bundle", "agent_memory.review_ui.view"),
    ("agent_memory.review_ui.server", "agent_memory.review_ui.view"),
    ("agent_memory.review_ui.server", "agent_memory.review_ui.render"),
    ("agent_memory.commands", "agent_memory.commands.land"),
    ("agent_memory.commands", "agent_memory.commands.routing"),
    ("agent_memory.commands", "agent_memory.commands.misc"),
    ("agent_memory.commands.misc", "agent_memory.commands.routing"),
    ("agent_memory.commands", "agent_memory.commands.login"),
    ("agent_memory.commands", "agent_memory.commands.doctor"),
    ("agent_memory.commands", "agent_memory.commands.triage"),
    ("agent_memory.commands.login", "agent_memory.commands.routing"),
    ("agent_memory.cli", "agent_memory.commands.login"),
    ("agent_memory.cli", "agent_memory.commands.doctor"),
    ("agent_memory.cli", "agent_memory.commands.triage"),
    ("agent_memory.cli", "agent_memory.review_ui.server"),
    ("agent_memory.cli", "agent_memory.commands.land"),
    ("agent_memory.cli", "agent_memory.commands.routing"),
    ("agent_memory.cli", "agent_memory.commands.misc"),
}

REPO_MODULES = {
    path.stem for path in SCRIPTS.glob("*.py") if not path.name.startswith("test_")
} | {"agent_memory", "agent_memory_assets", "agent_memory_server"}

MAX_MODULE_LINES = 800


def module_name(path: Path) -> str:
    rel = path.relative_to(SCRIPTS).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def imported_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module is None:
                continue
            resolved_sub = False
            if node.module == "agent_memory" or node.module.startswith("agent_memory."):
                for alias in node.names:
                    candidate = f"{node.module}.{alias.name}"
                    if candidate in LAYERS:
                        targets.add(candidate)
                        resolved_sub = True
            if not resolved_sub:
                targets.add(node.module)
    return targets


class ArchitectureTest(unittest.TestCase):
    def _package_files(self):
        return sorted(
            p for p in PKG.rglob("*.py") if "__pycache__" not in p.parts
        )

    def test_every_submodule_is_assigned_a_layer(self):
        for path in self._package_files():
            name = module_name(path)
            if name in ("agent_memory", "agent_memory.__main__"):
                continue
            self.assertIn(name, LAYERS, f"{name} must be declared in LAYERS")

    def test_imports_obey_layer_dag_and_have_no_cycles(self):
        graph = {name: set() for name in LAYERS}
        for path in self._package_files():
            src = module_name(path)
            if src not in LAYERS:
                continue
            src_layer = LAYERS[src]
            for target in imported_targets(path):
                if target not in LAYERS or target == src:
                    continue
                dst_layer = LAYERS[target]
                if dst_layer > src_layer:
                    self.fail(f"layer violation: {src} (L{src_layer}) imports {target} (L{dst_layer})")
                if dst_layer == src_layer and (src, target) not in ALLOWED_SAME_LAYER:
                    self.fail(f"undeclared same-layer import: {src} -> {target}")
                graph[src].add(target)

        # Cycle check via DFS coloring.
        visiting, visited = set(), set()

        def dfs(node, trail):
            visiting.add(node)
            for nxt in sorted(graph.get(node, ())):
                if nxt in visiting:
                    self.fail(f"import cycle detected: {' -> '.join(trail + [nxt])}")
                if nxt not in visited:
                    dfs(nxt, trail + [nxt])
            visiting.remove(node)
            visited.add(node)

        for node in sorted(graph):
            if node not in visited:
                dfs(node, [node])

    def test_cli_package_uses_stdlib_and_repo_modules_only(self):
        allowed_roots = set(sys.stdlib_module_names) | REPO_MODULES
        for path in self._package_files():
            for target in imported_targets(path):
                root = target.split(".", 1)[0]
                self.assertIn(
                    root,
                    allowed_roots,
                    f"{path.relative_to(ROOT)} imports non-stdlib module {root!r}",
                )

    def test_init_is_a_pure_facade_with_no_definitions(self):
        init_path = PKG / "__init__.py"
        tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
        defs = [
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        self.assertEqual(defs, [], f"agent_memory/__init__.py should stay a pure facade, found: {defs}")

    def test_no_submodule_is_shadowed_by_a_non_module_attribute(self):
        import types

        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))
        import agent_memory

        for mod_name in sorted(LAYERS):
            parts = mod_name.split(".")
            parent = agent_memory
            for part in parts[1:]:
                attr = getattr(parent, part)
                self.assertIsInstance(
                    attr,
                    types.ModuleType,
                    f"{mod_name} is shadowed on its parent package by {type(attr).__name__}",
                )
                parent = attr

    def test_no_submodule_grows_back_into_a_monolith(self):
        for path in self._package_files():
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(
                lines,
                MAX_MODULE_LINES,
                f"{path.relative_to(ROOT)} is {lines} lines (limit {MAX_MODULE_LINES})",
            )


if __name__ == "__main__":
    unittest.main()
