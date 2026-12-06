"""C12 contract: credentials and the SEC User-Agent are read from the
environment in exactly one module, ``infrastructure/config/settings.py``.

Everything else gets them from ``Settings`` (API keys, as ``SecretStr``) or
from ``settings.sec_user_agent()`` passed in by the caller (D-68). Checked
on the AST of every module under ``src/gotham``, interface included:
``os.getenv``/``os.environ.get``/``os.environ[...]``/``env_str``/``env_bool``
with a literal name ending in ``_API_KEY``, ``_TOKEN``, ``_SECRET``,
``_PASSWORD`` or equal to ``SEC_USER_AGENT``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "gotham"
OWNER = "infrastructure/config/settings.py"
SECRET = re.compile(r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD)$|^SEC_USER_AGENT$")
READERS = {"getenv", "get", "env_str", "env_bool"}


def _reads(source: str) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(source)):
        name = None
        if isinstance(node, ast.Call) and node.args:
            func = node.func
            fname = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            if fname in READERS and isinstance(node.args[0], ast.Constant):
                if fname != "get" or (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "environ"
                ):
                    name = node.args[0].value
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
            if node.value.attr == "environ" and isinstance(node.slice, ast.Constant):
                name = node.slice.value
        if isinstance(name, str) and SECRET.search(name):
            found.append((node.lineno, name))
    return found


def test_credentials_are_read_only_in_settings():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == OWNER:
            continue
        offenders += [f"{rel}:{line} {name}" for line, name in _reads(path.read_text())]
    assert offenders == []


def test_the_check_sees_each_form():
    src = (
        "import os\n"
        "a = os.getenv('GROQ_API_KEY')\n"
        "b = os.environ.get('SEC_USER_AGENT', '')\n"
        "c = os.environ['REDIS_PASSWORD']\n"
        "d = env_str('GITHUB_TOKEN')\n"
        "e = os.getenv('MONGODB_URI')\n"
        "f = payload.get('X_API_KEY')\n"
    )
    assert [n for _, n in _reads(src)] == [
        "GROQ_API_KEY",
        "SEC_USER_AGENT",
        "REDIS_PASSWORD",
        "GITHUB_TOKEN",
    ]
    assert _reads(Path(SRC / OWNER).read_text())  # the owner really reads them
