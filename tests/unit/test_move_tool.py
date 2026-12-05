"""tools/quality/move.py: move a module into src/gotham and carry its ratchets."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "move_tool", ROOT / "tools/quality/move.py"
)
move_tool = importlib.util.module_from_spec(_spec)
sys.modules["move_tool"] = move_tool
_spec.loader.exec_module(move_tool)


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "utilities/helpers").mkdir(parents=True)
    (tmp_path / "utilities/helpers/period_utils.py").write_text(
        "def f():\n    return 1\n"
    )
    (tmp_path / "src/gotham/domain").mkdir(parents=True)
    (tmp_path / "src/gotham/__init__.py").write_text("")
    (tmp_path / "src/gotham/domain/__init__.py").write_text("")
    (tmp_path / ".basedpyright").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "ruff-baseline.toml").write_text(
        '# header\n\n[lint.per-file-ignores]\n"a/z.py" = ["F401"]\n"utilities/helpers/period_utils.py" = ["F401"]\n'
    )
    (tmp_path / ".basedpyright/baseline.json").write_text(
        json.dumps({"files": {"./utilities/helpers/period_utils.py": [{"code": "x"}]}})
    )
    (tmp_path / "tests/coverage_floor.json").write_text(
        json.dumps(
            {"total": 50.0, "files": {"utilities/helpers/period_utils.py": 80.0}}
        )
    )
    git("add", "-A")
    git("commit", "-qm", "init")
    return tmp_path


OLD = Path("utilities/helpers/period_utils.py")
NEW = Path("src/gotham/domain/periods/fiscal.py")


def test_move_rekeys_every_ratchet_and_leaves_a_stub(repo):
    actions = move_tool.move(OLD, NEW, root=repo)
    assert actions == [
        f"git mv {OLD} {NEW}",
        "create src/gotham/domain/periods/__init__.py",
        f"stub {OLD} -> gotham.domain.periods.fiscal",
    ]
    assert (repo / NEW).read_text() == "def f():\n    return 1\n"
    assert (repo / "src/gotham/domain/periods/__init__.py").is_file()
    stub = (repo / OLD).read_text()
    assert 'alias_module(__name__, "gotham.domain.periods.fiscal")' in stub
    ruff = (repo / "ruff-baseline.toml").read_text()
    assert '"src/gotham/domain/periods/fiscal.py" = ["F401"]' in ruff
    assert "utilities/helpers/period_utils.py" not in ruff
    assert ruff.index('"a/z.py"') < ruff.index('"src/gotham')  # still sorted
    pyright = json.loads((repo / ".basedpyright/baseline.json").read_text())
    assert list(pyright["files"]) == ["./src/gotham/domain/periods/fiscal.py"]
    cov = json.loads((repo / "tests/coverage_floor.json").read_text())
    assert cov["files"] == {"src/gotham/domain/periods/fiscal.py": 80.0}
    subprocess.run(
        ["git", "commit", "-qam", "move"], cwd=repo, check=True, capture_output=True
    )
    history = subprocess.run(
        ["git", "log", "--oneline", "--follow", "--", str(NEW)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert [line.split(" ", 1)[1] for line in history] == [
        "move",
        "init",
    ]  # history follows


def test_dry_run_changes_nothing(repo):
    move_tool.move(OLD, NEW, root=repo, dry_run=True)
    assert (repo / OLD).read_text() == "def f():\n    return 1\n"
    assert not (repo / NEW).exists()


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("missing.py", "src/gotham/domain/x.py", "does not exist"),
        (str(OLD), "elsewhere/x.py", "must be under src/gotham/"),
        (str(OLD), "src/gotham/domain/__init__.py", "already exists"),
        (
            "utilities/helpers/period_utils.txt",
            "src/gotham/domain/x.py",
            "only .py files",
        ),
    ],
)
def test_bad_moves_are_refused(repo, old, new, message):
    with pytest.raises(SystemExit, match=message):
        move_tool.move(Path(old), Path(new), root=repo)


def test_module_name():
    assert (
        move_tool.module_name(Path("src/gotham/domain/forms.py"))
        == "gotham.domain.forms"
    )
    assert (
        move_tool.module_name(Path("src/gotham/domain/periods/__init__.py"))
        == "gotham.domain.periods"
    )
