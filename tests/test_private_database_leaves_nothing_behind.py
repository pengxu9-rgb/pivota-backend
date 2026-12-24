"""tests/_private_database.py: what a swapped database leaves in the process is undone, and only that."""
import sys
import types

import pytest

import db.database as dbmod
from tests._private_database import nothing_left_behind


def _module(monkeypatch, name, **values):
    module = types.ModuleType(name)
    vars(module).update(values)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_a_late_import_gets_the_shared_handle_and_new_marks_are_cleared(monkeypatch):
    private, foreign = object(), object()
    early = _module(monkeypatch, "early_module", database=dbmod.database, _DDL_READY=True, _LINKS_DDL_READY=False)
    other = _module(monkeypatch, "other_module", database=foreign, enabled=False)
    with nothing_left_behind() as handles:
        handles.append(private)
        late = _module(monkeypatch, "late_module", database=private, db=private, _DDL_READY=True)
        early._LINKS_DDL_READY = other.enabled = True
    assert late.database is late.db is dbmod.database
    assert late._DDL_READY is False and early._LINKS_DDL_READY is False
    # Not ours: a mark that was set before, another handle, a switch that is no mark.
    assert early._DDL_READY is True and other.database is foreign and other.enabled is True


def test_entering_after_the_swap_is_refused(monkeypatch):
    private = object()
    monkeypatch.setattr(dbmod, "database", private)
    with pytest.raises(RuntimeError, match="after the swap"):
        with nothing_left_behind() as handles:
            handles.append(private)


def test_it_also_cleans_up_after_a_failure(monkeypatch):
    private = object()
    with pytest.raises(RuntimeError):
        with nothing_left_behind() as handles:
            handles.append(private)
            late = _module(monkeypatch, "late_module", database=private, _schema_ready=True)
            raise RuntimeError("setup failed")
    assert late.database is dbmod.database and late._schema_ready is False
