"""Logger calls in app/main.py must not name credentials (semgrep logger-credential-disclosure, CWE-532)."""
import ast
import re
from pathlib import Path

import pytest

_WORDS = re.compile(r"password|secret|token|api[ _-]?key|credential", re.I)
_LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}


_ROOT = Path(__file__).parent.parent
_FILES = [_ROOT / "app" / "main.py", _ROOT.parent / "bridge" / "audiobookshelf" / "bridge_abs" / "bookdoe.py"]


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
def test_log_calls_avoid_credential_words(path):
    tree = ast.parse(path.read_text())
    bad = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _LEVELS
                and isinstance(node.func.value, ast.Name) and node.func.value.id in ("log", "logger")):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _WORDS.search(arg.value):
                    bad.append((node.lineno, arg.value))
    assert not bad, bad
