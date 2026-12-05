"""Pin WHICH .env file the config modules load (S3.4 moved them).

`load_dotenv()` with no path walks up from the CALLING module's folder, not
the working directory; the normalization config loads `<its folder>/.env`.
Moving the modules must not change the file they find:

- filings/earnings: the first `.env` walking up from the module is the repo
  root's, so no `.env` may sit between the module and the root;
- normalization: `<module folder>/.env` does not exist, so it loads nothing
  (as before the move). C1 replaces all of this with one Settings object.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "module",
    ["gotham.infrastructure.config.filings", "gotham.infrastructure.config.earnings"],
)
def test_dotenv_walk_reaches_the_repo_root_first(module):
    import importlib

    folder = Path(importlib.import_module(module).__file__).resolve().parent
    assert ROOT in folder.parents
    between = [d for d in [folder, *folder.parents] if d != ROOT and ROOT in d.parents]
    assert [d for d in between if (d / ".env").exists()] == []


def test_normalization_config_env_file_is_absent(monkeypatch):
    from gotham.infrastructure.config import normalization as config

    seen = []
    monkeypatch.setattr(config, "load_dotenv", lambda path: seen.append(path))
    config.load_env_file()
    (path,) = seen
    assert path == Path(config.__file__).parent / ".env"
    assert not path.exists()
