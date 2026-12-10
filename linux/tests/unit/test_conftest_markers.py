"""The skip reasons of the opt-out markers (tests/conftest.py `pytest_collection_modifyitems`): a checkout of
`linux/` without the repository history must say so plainly instead of reporting a green run with the
differential tests silently absent."""

import pytest

from tests import conftest
from tests.oracle import lua_oracle


class Item:
    def __init__(self, marker):
        self.marker, self.added = marker, []

    def get_closest_marker(self, name):
        return object() if name == self.marker else None

    def add_marker(self, mark):
        self.added.append(mark)


class Config:
    def __init__(self, expression=""):
        self.expression = expression

    def getoption(self, name):
        assert name == "-m"
        return self.expression


def skip_reasons(item, expression="", monkeypatch=None, lua=True, history=True, server=True):
    monkeypatch.setattr(conftest, "_lua_available", lambda: lua)
    monkeypatch.setattr(conftest, "_server_up", lambda: server)
    monkeypatch.setattr(lua_oracle, "commit_available", lambda commit=lua_oracle.MAC_COMMIT: history)
    conftest.pytest_collection_modifyitems(Config(expression), [item])
    return [mark.mark.kwargs["reason"] for mark in item.added]


def test_oracle_tests_without_the_git_history_are_skipped_with_that_exact_reason(monkeypatch):
    assert skip_reasons(Item("oracle"), monkeypatch=monkeypatch, history=False) == \
        ["reference Lua not available: needs git history with 6321b2c"]
    assert lua_oracle.MAC_COMMIT == "6321b2c"


def test_oracle_tests_without_the_lua_library_name_the_library(monkeypatch):
    assert skip_reasons(Item("oracle"), monkeypatch=monkeypatch, lua=False) == \
        ["reference Lua not available: liblua5.3.so.0 is not installed"]


def test_oracle_tests_with_both_prerequisites_are_not_skipped(monkeypatch):
    assert skip_reasons(Item("oracle"), monkeypatch=monkeypatch) == []


def test_naming_the_marker_keeps_the_test_so_that_a_missing_prerequisite_fails_it(monkeypatch):
    assert skip_reasons(Item("oracle"), "oracle", monkeypatch=monkeypatch, history=False, lua=False) == []
