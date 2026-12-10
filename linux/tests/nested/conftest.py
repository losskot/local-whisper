"""Fixtures for the nested-session (L4) tests. Everything here is opt-in (`-m nested`, see
tests/conftest.py); the shared autouse guard `forbidden_calls` stays active, so every command
the harness runs is also checked against the owner-only rules of PLAN section 0."""

import pytest

from tests.nested.shellharness import NestedError, NestedShell


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    setattr(item, "rep_" + call.when, outcome.get_result())


@pytest.fixture
def make_nested_shell(request):
    """Factory: `make_nested_shell(extensions=(...), extension_dirs={...}, extra_env={...})`
    returns a started NestedShell. At teardown every shell is stopped (its scratch directory is
    kept when the test failed), and the test errors when a process of the nested session
    survived or when the set of live gnome-shell processes changed."""
    shells = []

    def make(**options):
        shell = NestedShell(**options)
        shells.append(shell)       # registered first so a failed start is still torn down
        return shell.start()

    yield make
    failed = bool(getattr(request.node, "rep_call", None) and request.node.rep_call.failed)
    problems = []
    for shell in reversed(shells):
        shell.keep = shell.keep or failed
        try:
            shell.stop()
            shell.assert_live_shell_unchanged()
        except NestedError as exc:
            problems.append(str(exc))
    if problems:
        pytest.fail("nested session teardown: " + " | ".join(problems), pytrace=False)


@pytest.fixture
def nested_shell(make_nested_shell):
    """A started nested headless GNOME Shell with only the harness extension enabled."""
    return make_nested_shell()
