"""Small process-local read cache. Authorization always runs before lookup.

In-process writes invalidate immediately and again after commit. Other processes
or direct SQL changes become visible within the short TTL, without polling SQL.
Never use this cache for authentication, job ownership or scoring decisions.
"""
from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import monotonic

from sqlalchemy import event
from sqlalchemy.orm import Session

TTL_SECONDS = 15
MAX_ENTRIES = 256
_lock = RLock()
_generation = 0
_entries = OrderedDict()


def invalidate():
    global _generation
    with _lock:
        _generation += 1
        _entries.clear()


def cache_key(db, *scope):
    # Never cache observations of this session's uncommitted changes.
    if db.new or db.dirty or db.deleted or db.info.get("read_cache_write"):
        return None
    bind = db.get_bind()
    with _lock:
        return (_generation, getattr(bind, "engine", bind), *scope)


def get(key):
    if key is None:
        return None
    with _lock:
        entry = _entries.get(key)
        if entry is None:
            return None
        expiry, value = entry
        if expiry <= monotonic():
            del _entries[key]
            return None
        _entries.move_to_end(key)
        return deepcopy(value)


def put(key, value):
    if key is None:
        return value
    with _lock:
        # An overlapping writer must not repopulate an invalidated generation.
        if key[0] == _generation:
            _entries[key] = (monotonic() + TTL_SECONDS, deepcopy(value))
            _entries.move_to_end(key)
            while len(_entries) > MAX_ENTRIES:
                _entries.popitem(last=False)
    return value


@event.listens_for(Session, "after_flush")
def _flushed(session, context):
    session.info["read_cache_write"] = True
    invalidate()


@event.listens_for(Session, "do_orm_execute")
def _bulk_write(state):
    if state.is_update or state.is_delete or state.is_insert:
        state.session.info["read_cache_write"] = True
        invalidate()


@event.listens_for(Session, "after_commit")
def _committed(session):
    if not session.in_nested_transaction() and session.info.pop("read_cache_write", False):
        invalidate()


@event.listens_for(Session, "after_soft_rollback")
def _rolled_back(session, previous_transaction):
    if not session.in_transaction() and session.info.pop("read_cache_write", False):
        invalidate()
