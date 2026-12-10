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


def test_wake_tests_skip_without_the_venv_unless_selected(monkeypatch, tmp_path):
    monkeypatch.delenv("LW_TEST_WAKE_VENV", raising=False)
    quiet, loud = FakeItem("wake"), FakeItem("wake")
    apply("", quiet)
    assert quiet.added and "LW_TEST_WAKE_VENV" in quiet.added[0] and "wake-setup.sh" in quiet.added[0]
    apply("wake", loud)
    assert loud.added == []                         # named in -m: a missing venv fails the test instead
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text("#!/bin/sh\n")
    monkeypatch.setenv("LW_TEST_WAKE_VENV", str(tmp_path / "venv"))
    not_executable = FakeItem("wake")
    apply("", not_executable)
    assert not_executable.added                     # a file without the execute bit is no interpreter
    python.chmod(0o755)
    ready = FakeItem("wake")
    apply("", ready)
    assert ready.added == []


def test_the_wake_venv_is_never_taken_from_the_owners_home(monkeypatch, tmp_path):
    """Only LW_TEST_WAKE_VENV counts: a venv at the real default location does not unlock the tests."""
    mod = conftest_module()
    monkeypatch.delenv("LW_TEST_WAKE_VENV", raising=False)
    monkeypatch.setenv("LW_HOME", str(tmp_path))
    (tmp_path / "wake-venv" / "bin").mkdir(parents=True)
    (tmp_path / "wake-venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (tmp_path / "wake-venv" / "bin" / "python").chmod(0o755)
    assert mod.wake_venv_python() is None
