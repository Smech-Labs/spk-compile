"""Source-level guards; these do not establish guest-session functionality."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "spk-compile.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


def phase(name):
    return next(node for node in TREE.body if isinstance(node, ast.FunctionDef) and node.name == name)


class PowerConfigTests(unittest.TestCase):
    def test_kernel_requests_user_namespaces_for_systemd_private_users(self):
        node = phase("phase_kernel")
        extras = next(node.value for node in ast.walk(node)
                      if isinstance(node, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "extras" for t in node.targets))
        # olddefconfig/build verification remains necessary; this checks the request.
        self.assertIn("CONFIG_USER_NS=y", ast.literal_eval(extras.args[0]))

    def test_upower_does_not_disable_user_namespace_sandbox(self):
        node = phase("phase_upower")
        literals = [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        self.assertNotIn("PrivateUsers=no", "\n".join(literals))
        self.assertNotIn("RestrictNamespaces=no", "\n".join(literals))

    def test_upower_removes_previous_sandbox_override(self):
        node = phase("phase_upower")
        self.assertIn("10-smechos.conf", [n.value for n in ast.walk(node)
                                         if isinstance(n, ast.Constant) and isinstance(n.value, str)])
