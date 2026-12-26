"""Межі D7: цикли завантаження й транзитивні залежності домену."""

import ast
import sys
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "price_radar/app"
CORE = {"app.analysis", "app.history.contract", "app.package_history", "app.product_identity"}
ADAPTERS = {"app.browser", "app.db", "app.history.storage", "app.http", "app.panel", "app.server", "app.ui"}


def imports(tree: ast.AST, package: str, files: dict[str, Path], *, eager: bool):
    # Імпорти для типізації не виконуються. Локальні імпорти не обходять межу домену.
    if isinstance(tree, ast.If) and (isinstance(tree.test, ast.Name) and tree.test.id == "TYPE_CHECKING"
                                    or isinstance(tree.test, ast.Attribute) and tree.test.attr == "TYPE_CHECKING"):
        for child in tree.orelse:
            yield from imports(child, package, files, eager=eager)
    elif eager and isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    elif isinstance(tree, ast.Import):
        for name in tree.names:
            yield name.name.removeprefix("price_radar.")
    elif isinstance(tree, ast.ImportFrom):
        target = resolve_name("." * tree.level + (tree.module or ""), package).removeprefix("price_radar.")
        for name in tree.names:
            member = target + "." + name.name
            yield member if member in files else target
    else:
        for child in ast.iter_child_nodes(tree):
            yield from imports(child, package, files, eager=eager)


def module_name(path: Path) -> str:
    relative = path.parent if path.name == "__init__.py" else path.with_suffix("")
    return ".".join(("app", *relative.parts))


def check(root: Path) -> None:
    files = {module_name(path.relative_to(root)): path for path in root.rglob("*.py")}
    graph, all_imports = {}, {}
    for module, path in files.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        package = module if path.name == "__init__.py" else module.rpartition(".")[0]
        graph[module] = set(imports(tree, package, files, eager=True)) & files.keys() - {module}
        all_imports[module] = set(imports(tree, package, files, eager=False))
    for module in files:
        parent = module.rpartition(".")[0]
        if parent in files:
            all_imports[module].add(parent)
            # Пакет виконується перед дитиною, крім випадку, коли сам її завантажує.
            if not any(dep == module or dep.startswith(module + ".") for dep in graph[parent]):
                graph[module].add(parent)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise SystemExit("Цикл імпортів: " + " → ".join(exc.args[1])) from None

    visited = set()
    queue = [(name,) for name in sorted(CORE)]
    while queue:
        path = queue.pop()
        module = path[-1]
        if module in visited:
            continue
        visited.add(module)
        for target in sorted(all_imports[module]):
            top = target.partition(".")[0]
            if top in sys.stdlib_module_names:
                continue
            if (top != "app" or any(target == name or target.startswith(name + ".") for name in ADAPTERS)
                    or target.startswith("app.providers.") and target in files and target != "app.providers.base"):
                raise SystemExit("Ядро залежить від адаптера: " + " → ".join((*path, target)))
            if target in files:
                queue.append((*path, target))


if __name__ == "__main__":
    check(APP)
