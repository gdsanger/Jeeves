"""The views package stays split cleanly (see the ``jeeves.web.views`` docstring, #119)."""

import ast
import pkgutil
from pathlib import Path

from django.test import SimpleTestCase

from jeeves.web import views

PACKAGE = Path(views.__file__).parent


def _area_modules() -> list[str]:
    return [m.name for m in pkgutil.iter_modules([str(PACKAGE)])]


def _module_level_names(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


class ViewsPackageContract(SimpleTestCase):
    def test_no_area_module_shadows_a_name_of_the_package(self):
        tree = ast.parse((PACKAGE / "__init__.py").read_text())
        bound = _module_level_names(tree)
        # Names the package imports from its own submodules are fine.
        own = {
            a.asname or a.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.level == 1
            for a in node.names
        }
        clashes = sorted(set(_area_modules()) & (bound - own))
        self.assertEqual(clashes, [], "an area module would replace these package names")

    def test_area_modules_never_import_the_package_module(self):
        for name in _area_modules():
            tree = ast.parse((PACKAGE / f"{name}.py").read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 1 and not node.module:
                    self.fail(f"views/{name}.py imports from the package itself")

    def test_common_imports_no_other_view_module(self):
        tree = ast.parse((PACKAGE / "common.py").read_text())
        relative = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level]
        self.assertEqual(relative, [])
