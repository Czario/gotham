"""Keep old import paths working while code moves into gotham (Stage 3 only).

A moved module leaves a stub at its old path containing exactly::

    from gotham._compat import alias_module
    alias_module(__name__, "gotham.<layer>.<module>")

``alias_module`` imports the new module and puts it in ``sys.modules`` under the
old name. Python's import system returns ``sys.modules[name]`` after running a
module, so the old name and the new name are the same module object: attribute
access, ``from old import x`` and ``monkeypatch.setattr("old.x", ...)`` all reach
the moved code, and behavior cannot drift between two copies.

Do not add new imports of an old path. Step S3.17 deletes every stub and this
module (docs/refactor/02-plan.md).
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

#: old module name -> new module name, for every alias created in this process.
ALIASES: dict[str, str] = {}


def alias_module(old_name: str, new_name: str) -> ModuleType:
    """Make ``old_name`` refer to the module ``new_name`` and return it."""
    module = importlib.import_module(new_name)
    sys.modules[old_name] = module
    ALIASES[old_name] = new_name
    return module
