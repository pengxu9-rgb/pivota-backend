"""For a test that swaps the app's `database` for one of its own.

monkeypatch puts back what the test itself replaced. It cannot know two things: a module first
imported during the swap took the private handle for good, and a "table made" mark set during the
swap speaks of the private database. A later file in the same process would then write to a closed
handle, or miss its table.
"""
import contextlib
import re
import sys

_MARK = re.compile(r"(?i)(ddl|schema|tables?)_(ready|checked)$")


def _marks():
    return {(name, attr) for name, mod in list(sys.modules.items())
            for attr, value in list(getattr(mod, "__dict__", {}).items())
            if value is True and isinstance(attr, str) and _MARK.search(attr)}


@contextlib.contextmanager
def nothing_left_behind():
    """Enter it BEFORE the swap. Yields a list: append each private handle to it. At the end every
    module that still holds one gets the shared handle back, and every mark set meanwhile is
    cleared (making a table that is already there does nothing)."""
    import db.database as dbmod

    shared, before, private = dbmod.database, _marks(), []
    try:
        yield private
    finally:
        if any(handle is shared for handle in private):
            raise RuntimeError("nothing_left_behind() was entered after the swap: the shared handle is unknown")
        for name, attr in _marks() - before:
            setattr(sys.modules[name], attr, False)
        for mod in list(sys.modules.values()):
            for attr, value in list(getattr(mod, "__dict__", {}).items()):
                if any(value is handle for handle in private):
                    setattr(mod, attr, shared)
