"""Architectural and runtime isolation; never opens the real X project."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
# The draft CLI stays on the standard library. The separate admin ASGI app is
# the only place these optional packages may be imported.
_ADMIN_IMPORTS = {"jwt", "starlette", "cryptography", "uvicorn"}


class XIsolationTests(unittest.TestCase):
    def test_runtime_imports_are_only_stdlib_or_own_package(self):
        """X cannot become a required dependency of a WeChat command."""
        allowed = sys.stdlib_module_names | {"wechat_studio"}
        admin = ROOT / "wechat_studio" / "admin"
        for source in (ROOT / "wechat_studio").rglob("*.py"):
            permitted = allowed | (_ADMIN_IMPORTS if admin in source.parents else set())
            with self.subTest(source=source.name):
                tree = ast.parse(source.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertIn(alias.name.split(".")[0], permitted)
                    elif isinstance(node, ast.ImportFrom) and node.level == 0:
                        self.assertIn((node.module or "").split(".")[0], permitted)
                self.assertNotIn("xautoposter", {
                    alias.name.split(".")[0]
                    for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names
                })

    def test_default_cli_ignores_x_credentials_and_state_without_network(self):
        """Poisoned X locations stay unopened even when X env names are present."""
        script = r'''
import importlib.abc
import json
from pathlib import Path
import sys

project, forbidden = map(Path, sys.argv[1:3])
sys.path.insert(0, str(project))

class NoXImport(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "xautoposter" or fullname.startswith("xautoposter."):
            raise AssertionError("X import attempted")

connections = []
def audit(event, args):
    if event in ("open", "sqlite3.connect") and args:
        value = args[0]
        if isinstance(value, (str, bytes, Path)):
            path = Path(value.decode() if isinstance(value, bytes) else value).absolute()
            if path == forbidden or forbidden in path.parents:
                raise AssertionError("X state/config/credential path attempted")
            if event == "sqlite3.connect":
                connections.append(str(path))
    if event in ("socket.connect", "subprocess.Popen", "os.system", "os.exec"):
        raise AssertionError("Unexpected external operation")

sys.meta_path.insert(0, NoXImport())
sys.addaudithook(audit)
from wechat_studio.cli import main
assert main(["status"]) == 0
assert connections == [str(Path("state/wechat.sqlite3").absolute())], connections
assert not any(name == "xautoposter" or name.startswith("xautoposter.") for name in sys.modules)
'''
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            forbidden = root / "existing-x-state"
            forbidden.mkdir()
            sentinel = forbidden / "x.sqlite3"
            sentinel.write_bytes(b"X state remains untouched")
            env = {
                "PATH": os.defpath,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONIOENCODING": "utf-8",
                "DATABASE_URL": "sqlite:///" + str(sentinel),
                "X_STATE_PATH": str(sentinel),
                "X_CONFIG": str(forbidden / "settings.json"),
                "OPENAI_API_KEY": "test-key-must-not-be-used",
                "BUFFER_ACCESS_TOKEN": "test-token-must-not-be-used",
            }
            result = subprocess.run(
                [sys.executable, "-c", script, str(ROOT), str(forbidden)],
                cwd=root, env=env, text=True, capture_output=True, timeout=20, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            status = json.loads(result.stdout)
            self.assertEqual(status["mode"], "mock")
            self.assertFalse(status["schedule_enabled"])
            self.assertFalse(status["upload_enabled"])
            self.assertEqual(status["actual_publications"], 0)
            self.assertEqual(status["actual_mass_sends"], 0)
            self.assertEqual(sentinel.read_bytes(), b"X state remains untouched")
            self.assertEqual(set(forbidden.iterdir()), {sentinel})

    def test_scheduler_and_live_capabilities_remain_unavailable(self):
        from wechat_studio.config import settings
        from wechat_studio.safety import WorkflowError

        checked_in = settings(ROOT / "config/wechat.json")
        self.assertFalse(checked_in["schedule_enabled"])
        self.assertFalse(checked_in["paid_model_enabled"])
        self.assertFalse(checked_in["upload_enabled"])
        for change in ({"mode": "live"}, {"schedule_enabled": True},
                       {"paid_model_enabled": True}):
            with self.subTest(change=change):
                with self.assertRaisesRegex(WorkflowError, "live_capability_unconfirmed"):
                    settings(overrides=change)

if __name__ == "__main__":
    unittest.main()
