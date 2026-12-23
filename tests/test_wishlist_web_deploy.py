"""Keep the web upgrade's installed modules complete and covered by its rollback snapshot."""

import ast
from pathlib import Path
import unittest

import yaml

from scripts.wishlist_web_snapshot import FILES

ROOT = Path(__file__).parents[1]
DOMAIN = "/opt/haven-wishlist/scripts/"


def walk(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from walk(task.get(section, []))


def installed_modules():
    """Return each destination and source module copied by an online web upgrade."""
    play = yaml.safe_load((ROOT / "ops/wishlist-web.yml").read_text(encoding="utf-8"))[1]
    browser = yaml.safe_load((ROOT / "ops/tasks/wishlist-browser-code.yml").read_text(encoding="utf-8"))
    result = {}
    for task in (*walk(play["tasks"]), *walk(browser)):
        copy = task.get("ansible.builtin.copy", {})
        if copy.get("src") != "../scripts/{{ item }}.py":
            continue
        loop = task["loop"]
        if loop == "{{ haven_web_modules }}":
            loop = play["vars"]["haven_web_modules"]
        result |= {copy["dest"].replace("{{ item }}", module): module for module in loop}
    return result


def wishlist_imports(module):
    tree = ast.parse((ROOT / f"scripts/{module}.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
            if node.module == "scripts":
                names = [f"scripts.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        yield from (name.removeprefix("scripts.") for name in names if name.startswith("scripts.wishlist_"))


class WebDeployTests(unittest.TestCase):
    def test_snapshot_covers_every_replaced_module(self):
        installed = installed_modules()
        self.assertIn(DOMAIN + "wishlist_fetch.py", installed)
        self.assertEqual(set(installed) - set(FILES), set())

    def test_domain_modules_are_upgraded_with_their_wishlist_imports(self):
        modules = {module for path, module in installed_modules().items() if path.startswith(DOMAIN)}
        missing = {(module, name) for module in modules for name in wishlist_imports(module) if name not in modules}
        self.assertEqual(missing, set())


if __name__ == "__main__":
    unittest.main()
