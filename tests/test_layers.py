"""The package layout is a layer stack; these tests keep imports pointing down it.

entry (rota/__init__, __main__, cli, and the public rota.models shim) > ui > engine > {providers, records}
> domain > system. Every import of a rota module counts, including function-local (lazy) imports and
imports under `if TYPE_CHECKING:`, and dynamic imports (`importlib.import_module("rota...")`, `__import__`) with a
literal module name, so a violation cannot hide inside a function body.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
PKG = SRC / "rota"

# Which layers each layer may import (its own layer is always allowed).
ALLOWED = {
    "entry": {"ui", "engine", "providers", "records", "domain", "system"},
    "ui": {"engine", "domain"},
    "engine": {"providers", "records", "domain", "system"},
    "providers": {"domain", "system"},
    "records": {"domain", "system"},
    "domain": set(),
    "system": set(),
}

# Explicit exceptions as (importing module, imported module). Empty on purpose: add an entry only with a
# comment saying why the edge is needed and what removes it.
EXCEPTIONS: set[tuple[str, str]] = set()

# Domain is pure rules: no file, process, network or database access.
DOMAIN_FORBIDDEN_IMPORTS = {
    # stdlib
    "fcntl",
    "builtins",
    "ctypes",
    "dbm",
    "glob",
    "http",
    "importlib",
    "io",
    "mmap",
    "msvcrt",
    "os",
    "pathlib",  # allowed under `if TYPE_CHECKING:` for annotations
    "pickle",
    "shelve",
    "shutil",
    "socket",
    "sqlite3",
    "subprocess",
    "tempfile",
    "urllib",
    # third-party I/O
    "filelock",
    "httpx",
    "keyring",
    "requests",
}


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    line: int
    type_checking: bool


def module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


MODULES = {module_name(p): p for p in sorted(PKG.rglob("*.py"))}


def layer(module: str) -> str:
    parts = module.split(".")
    if len(parts) == 1 or parts[1] in {"cli", "__main__", "models"}:
        return "entry"
    return parts[1]


def _type_checking_lines(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and (
            (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING")
            or (isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING")
        ):
            for child in node.body:
                for sub in ast.walk(child):
                    if hasattr(sub, "lineno"):
                        lines.add(sub.lineno)
    return lines


def _targets(module: str, is_package: bool, node: ast.Import | ast.ImportFrom) -> list[str]:
    """The rota modules an import statement loads (a `from pkg import sub` names the submodule)."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if alias.name.split(".")[0] == "rota"]
    if node.level:
        base = module.split(".") if is_package else module.split(".")[:-1]
        base = base[: len(base) - (node.level - 1)]
        source = ".".join(base + ([node.module] if node.module else []))
    else:
        source = node.module or ""
    if source.split(".")[0] != "rota":
        return []
    return [f"{source}.{a.name}" if f"{source}.{a.name}" in MODULES else source for a in node.names]


DYNAMIC_IMPORTERS = {"import_module", "__import__"}


def _dynamic_target(node: ast.Call) -> str | None:
    """The module a dynamic import call names: importlib.import_module("x"), import_module("x"), __import__("x")."""
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    if name not in DYNAMIC_IMPORTERS or not node.args:
        return None
    arg = node.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None


def _parse(module: str) -> ast.AST:
    return ast.parse(MODULES[module].read_text(encoding="utf-8"))


def scan(module: str, is_package: bool, tree: ast.AST) -> list[Edge]:
    out: list[Edge] = []
    guarded = _type_checking_lines(tree)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for target in _targets(module, is_package, node):
                out.append(Edge(module, target, node.lineno, node.lineno in guarded))
        elif isinstance(node, ast.Call):
            target = _dynamic_target(node)
            if target and target.split(".")[0] == "rota":
                out.append(Edge(module, target, node.lineno, node.lineno in guarded))
    return out


def edges() -> list[Edge]:
    out: list[Edge] = []
    for module, path in MODULES.items():
        out.extend(scan(module, path.name == "__init__.py", _parse(module)))
    return out


def external_imports(module: str) -> set[str]:
    return _external_imports_in(_parse(module))


def _external_imports_in(tree: ast.AST) -> set[str]:
    """Top-level names of non-rota modules a tree imports, ignoring imports under `if TYPE_CHECKING:`."""
    names: set[str] = set()
    guarded = _type_checking_lines(tree)
    for node in ast.walk(tree):
        if getattr(node, "lineno", None) in guarded:
            continue
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.add(node.module.split(".")[0])
    names.discard("rota")
    return names


EDGES = edges()


def _report(bad: list[Edge]) -> str:
    return "\n".join(f"{e.source}:{e.line} imports {e.target}" for e in bad)


def test_the_scan_sees_every_layer_and_lazy_imports():
    """Guard against a scanner that silently finds nothing."""
    assert {layer(m) for m in MODULES} == set(ALLOWED)
    lazy = [e for e in EDGES if e.source == "rota.engine.registry" and e.target == "rota.providers.builtin"]
    assert lazy, "the function-local built-in import in engine/registry.py was not seen"


def test_the_scan_sees_dynamic_imports():
    source = (
        "import importlib\n"
        "from importlib import import_module\n"
        "def f():\n"
        "    importlib.import_module('rota.providers.builtin')\n"
        "    import_module('rota.system.procs')\n"
        "    __import__('rota.records.history')\n"
        "    importlib.import_module('json')\n"
    )
    found = {e.target for e in scan("rota.domain.probe", False, ast.parse(source))}
    assert found == {"rota.providers.builtin", "rota.system.procs", "rota.records.history"}


def test_no_dynamic_import_of_a_non_literal_rota_module():
    """A computed module name cannot be checked, so src/rota does not use one."""
    bad = [
        f"{m}:{node.lineno}"
        for m in MODULES
        for node in ast.walk(_parse(m))
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id in DYNAMIC_IMPORTERS)
            or (isinstance(node.func, ast.Attribute) and node.func.attr in DYNAMIC_IMPORTERS)
        )
        and _dynamic_target(node) is None
    ]
    assert not bad, "dynamic import with a computed module name: " + ", ".join(bad)


def test_imports_point_down_the_layer_stack():
    bad = [
        e
        for e in EDGES
        if layer(e.target) != layer(e.source)
        and layer(e.target) not in ALLOWED[layer(e.source)]
        and (e.source, e.target) not in EXCEPTIONS
    ]
    assert not bad, "imports against the layer order:\n" + _report(bad)


def test_exceptions_are_still_needed():
    seen = {(e.source, e.target) for e in EDGES}
    stale = EXCEPTIONS - seen
    assert not stale, f"remove stale layer exceptions: {sorted(stale)}"


def test_internal_code_does_not_use_the_public_shims():
    """rota.models and rota.providers (the package itself) exist for plugins; rota code imports real paths."""
    bad = [
        e
        for e in EDGES
        if e.target in {"rota.models", "rota.providers"} and layer(e.source) != "entry"
    ]
    assert not bad, _report(bad)


def test_public_plugin_shim_stays_import_light():
    targets = {e.target for e in EDGES if e.source == "rota.providers"}
    assert targets == {"rota.domain.contract"}
    targets = {e.target for e in EDGES if e.source == "rota.models"}
    assert targets == {"rota.domain.models"}


def _family(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) < 3 or parts[1] != "providers":
        return None
    return parts[2]


def test_provider_families_keep_their_direction():
    """Allow-list of edges between provider subpackages. The only family-to-family edge is codex -> claude;
    every family may use the shared primitives (errors, locks, client_ids); the primitives import no family
    or adapter. The adapters (builtin, removal, demo) sit on top: no family or primitive imports them."""
    families = {"claude", "codex", "agy"}
    primitives = {"errors", "locks", "client_ids"}
    bad = []
    for e in EDGES:
        src, dst = _family(e.source), _family(e.target)
        if dst is None or src == dst:
            continue
        if src in families:
            if not (dst in primitives or (src, dst) == ("codex", "claude")):
                bad.append(e)
        elif src in primitives and dst not in primitives:
            bad.append(e)
    assert not bad, _report(bad)


def test_claude_storage_and_usage_never_import_the_switcher():
    """credentials/ and usage/ are collaborators of the switcher; snapshot may name it for type hints only."""
    switcher = "rota.providers.claude.switcher"
    bad = [
        e
        for e in EDGES
        if (e.target == switcher or e.target.startswith(switcher + "."))
        and not e.source.startswith(switcher)
        and not (e.source == "rota.providers.claude.snapshot" and e.type_checking)
        and e.source.startswith("rota.providers.claude.")
    ]
    assert not bad, _report(bad)


def test_domain_does_no_io():
    bad = {m: sorted(external_imports(m) & DOMAIN_FORBIDDEN_IMPORTS) for m in MODULES if layer(m) == "domain"}
    bad = {m: names for m, names in bad.items() if names}
    assert not bad, bad


# Method names that do file I/O on a Path (or a file-like object) when called.
FILE_IO_METHODS = {
    "open",
    "read_text",
    "write_text",
    "read_bytes",
    "write_bytes",
    "unlink",
    "mkdir",
    "touch",
    "iterdir",
    "glob",
    "rglob",
}


def _file_io_calls(tree: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "open")
            or (isinstance(node.func, ast.Attribute) and node.func.attr in FILE_IO_METHODS)
        )
    ]


def test_domain_never_calls_open():
    bad = [f"{m}:{line}" for m in MODULES if layer(m) == "domain" for line in _file_io_calls(_parse(m))]
    assert not bad, "domain does file I/O: " + ", ".join(bad)


def test_the_file_io_check_sees_path_and_builtins_calls():
    source = "def f(p):\n    open('x')\n    p.read_text()\n    builtins.open('x')\n    p.open()\n    p.mkdir()\n"
    assert sorted(_file_io_calls(ast.parse(source))) == [2, 3, 4, 5, 6]


def test_domain_may_import_pathlib_only_for_annotations():
    guarded = "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from pathlib import Path\n"
    assert _external_imports_in(ast.parse(guarded)) == {"typing"}
    unguarded = "from pathlib import Path\nimport builtins, importlib.util\n"
    found = _external_imports_in(ast.parse(unguarded))
    assert found == {"pathlib", "builtins", "importlib"} and found <= DOMAIN_FORBIDDEN_IMPORTS


@pytest.mark.parametrize(
    "folder",
    sorted({p.parent for p in PKG.rglob("*.py") if "__pycache__" not in p.parts}),
    ids=lambda p: str(p.relative_to(SRC)),
)
def test_every_package_folder_has_a_documented_init(folder):
    init = folder / "__init__.py"
    assert init.is_file(), f"{folder} has no __init__.py"
    assert ast.get_docstring(ast.parse(init.read_text(encoding="utf-8"))), f"{init} has no docstring"
