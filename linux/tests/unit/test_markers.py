"""Marker policy of tests/conftest.py: opt-in markers and prerequisite-based skips."""

import sys
import types

import pytest


def conftest_module():
    mod = sys.modules.get("tests.conftest") or sys.modules.get("conftest")
    if mod is None:
        mod = next(m for n, m in sys.modules.items() if n.endswith("conftest") and hasattr(m, "pytest_collection_modifyitems"))
    return mod


class FakeItem:
    def __init__(self, *markers):
        self.markers = set(markers)
        self.added = []

    def get_closest_marker(self, name):
        return name if name in self.markers else None

    def add_marker(self, marker):
        self.added.append(marker.kwargs.get("reason"))


def fake_config(expr):
    return types.SimpleNamespace(getoption=lambda name: expr)


def apply(expr, *items, server_up=True, lua_up=True):
    mod = conftest_module()
    orig = (mod._server_up, mod._lua_available)
    mod._server_up, mod._lua_available = (lambda: server_up), (lambda: lua_up)
    try:
        mod.pytest_collection_modifyitems(fake_config(expr), list(items))
    finally:
        mod._server_up, mod._lua_available = orig


@pytest.mark.parametrize("marker", ["nested", "pipewire", "xvfb"])
def test_opt_in_markers_run_only_when_named(marker):
    item = FakeItem(marker)
    apply("", item)
    assert item.added and "opt-in" in item.added[0]
    item = FakeItem(marker)
    apply(f"not {marker}", item)
    assert item.added
    item = FakeItem(marker)
    apply(marker, item)
    assert item.added == []
    item = FakeItem(marker)
    apply(f"server or {marker}", item)
    assert item.added == []


def test_server_tests_skip_when_the_server_is_down_unless_selected():
    quiet, loud, up = FakeItem("server"), FakeItem("server"), FakeItem("server")
    apply("", quiet, server_up=False)
    assert quiet.added and "8003" in quiet.added[0]
    apply("server", loud, server_up=False)
    assert loud.added == []
    apply("", up, server_up=True)
    assert up.added == []


def test_oracle_tests_skip_without_liblua_unless_selected():
    quiet, loud = FakeItem("oracle"), FakeItem("oracle")
    apply("", quiet, lua_up=False)
    assert quiet.added and "lua" in quiet.added[0]
    apply("oracle", loud, lua_up=False)
    assert loud.added == []


def test_unmarked_tests_are_untouched():
    item = FakeItem()
    apply("", item, server_up=False, lua_up=False)
    assert item.added == []
