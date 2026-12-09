"""Forked RQ work horses must not share the parent worker's database connections. The parent
reads the database during maintenance (the nightly trickle's setting), so its pool has
connections when it forks a horse."""

import os

import pytest
from sqlalchemy import text

from app.core.db import sync_session


def _backend_pid() -> int:
    with sync_session() as s:
        return int(s.execute(text("select pg_backend_pid()")).scalar_one())


# The test process has threads (testcontainers); the worker forks as RQ always has.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded")
def test_a_forked_child_gets_its_own_connection():
    parent = _backend_pid()  # the pool now holds this connection
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:  # the child: report its connection's backend, then leave without cleanup
        try:
            os.write(write, str(_backend_pid()).encode())
        finally:
            os._exit(0)
    os.close(write)
    child = int(os.read(read, 32).decode() or 0)
    os.waitpid(pid, 0)
    assert child and child != parent
    # The parent's connections still work (the child didn't close them on its way out). The
    # pool may hold others from earlier tests, so the next one isn't necessarily `parent`.
    assert _backend_pid() != child
