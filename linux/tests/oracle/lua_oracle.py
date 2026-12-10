"""Differential-test harness: the upstream Lua of the Mac app, run through the system liblua5.3.

ARCHITECTURE 9.2. The pure functions of hammerspoon/init.lua at commit 6321b2c are cut out by
line range (`git show`), loaded into a Lua state through ctypes, and called with the same
inputs as the Python port. Lua 5.3 is not the 5.4 of Hammerspoon; the string functions used
are identical.

    from tests.oracle import lua_oracle as lo
    if lo.available():
        lua = lo.text_state()                 # postProcess, isHallucination, ... as globals
        lua.call("postProcess", "um hello", None)    # -> "Hello"

`LuaState.call(name, *args)` takes str / int / bool / None arguments and returns the first
result as str (numbers too), bool, or None for nil. `LuaState.eval("return <expr>")` runs
a chunk; use `literal(value)` to splice a Python list / dict / str into the code as a Lua
table (None entries inside lists would leave holes, so do not use them).
"""

import ctypes
import functools
import re
import subprocess
from ctypes import c_char_p, c_int, c_longlong, c_size_t, c_void_p
from pathlib import Path

MAC_COMMIT = "6321b2c"
MAC_FILE = "hammerspoon/init.lua"
REPO_ROOT = Path(__file__).resolve().parents[3]

LUA_OK = 0
LUA_TNIL, LUA_TBOOLEAN, LUA_TNUMBER, LUA_TSTRING = 0, 1, 3, 4

# (first line, last line, text the first line must start with) in init.lua at MAC_COMMIT.
LINES = {
    "HALLUCINATIONS": (121, 128, "local HALLUCINATIONS"),
    "normalizeText..isHallucination": (362, 412, "local function normalizeText"),
    "curlErrorMessage": (555, 567, "local CURL_ERROR_MESSAGES"),
    "normalizeApiLang": (572, 598, "local function normalizeApiLang"),
    "joinApiText": (624, 635, "local function joinApiText"),
    "stripTimestamps": (2023, 2026, "local function stripTimestamps"),
}
TEXT_EXPORTS = ("normalizeText", "postProcess", "isHallucination", "normalizeApiLang", "joinApiText",
                "stripTimestamps", "curlErrorMessage")


class LuaError(RuntimeError):
    pass


_lib = None


def _load_lib():
    global _lib
    if _lib is None:
        lib = None
        for name in ("liblua5.3.so.0", "liblua5.3.so"):
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue
        if lib is None:
            raise LuaError("liblua5.3 is not installed")
        lib.luaL_newstate.restype = c_void_p
        lib.luaL_openlibs.argtypes = [c_void_p]
        lib.luaL_loadstring.argtypes = [c_void_p, c_char_p]
        lib.luaL_loadstring.restype = c_int
        lib.lua_pcallk.argtypes = [c_void_p, c_int, c_int, c_int, ctypes.c_long, c_void_p]
        lib.lua_pcallk.restype = c_int
        lib.lua_tolstring.argtypes = [c_void_p, c_int, ctypes.POINTER(c_size_t)]
        lib.lua_tolstring.restype = c_void_p
        lib.lua_toboolean.argtypes = [c_void_p, c_int]
        lib.lua_toboolean.restype = c_int
        lib.lua_type.argtypes = [c_void_p, c_int]
        lib.lua_type.restype = c_int
        lib.lua_settop.argtypes = [c_void_p, c_int]
        lib.lua_getglobal.argtypes = [c_void_p, c_char_p]
        lib.lua_getglobal.restype = c_int
        lib.lua_pushlstring.argtypes = [c_void_p, c_char_p, c_size_t]
        lib.lua_pushlstring.restype = c_void_p
        lib.lua_pushnil.argtypes = [c_void_p]
        lib.lua_pushboolean.argtypes = [c_void_p, c_int]
        lib.lua_pushinteger.argtypes = [c_void_p, c_longlong]
        lib.lua_close.argtypes = [c_void_p]
        _lib = lib
    return _lib


def lua_available() -> bool:
    try:
        _load_lib()
        return True
    except LuaError:
        return False


class LuaState:
    """One Lua state with the standard libraries; close() or use as a context manager."""

    def __init__(self):
        self._lib = _load_lib()
        self._state = self._lib.luaL_newstate()
        if not self._state:
            raise LuaError("luaL_newstate failed")
        self._lib.luaL_openlibs(self._state)

    def close(self):
        if self._state:
            self._lib.lua_close(self._state)
            self._state = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _result(self):
        """First (top) result as str / bool / None, then clear the stack."""
        lib, st = self._lib, self._state
        kind = lib.lua_type(st, -1)
        if kind == LUA_TNIL:
            value = None
        elif kind == LUA_TBOOLEAN:
            value = bool(lib.lua_toboolean(st, -1))
        else:
            size = c_size_t()
            ptr = lib.lua_tolstring(st, -1, ctypes.byref(size))
            if not ptr or kind not in (LUA_TSTRING, LUA_TNUMBER):
                lib.lua_settop(st, 0)
                raise LuaError(f"unsupported Lua result type {kind}")
            value = ctypes.string_at(ptr, size.value).decode("utf-8", "surrogateescape")
        lib.lua_settop(st, 0)
        return value

    def _error(self):
        size = c_size_t()
        ptr = self._lib.lua_tolstring(self._state, -1, ctypes.byref(size))
        message = ctypes.string_at(ptr, size.value).decode("utf-8", "replace") if ptr else "unknown Lua error"
        self._lib.lua_settop(self._state, 0)
        raise LuaError(message)

    def load(self, code: str):
        """Run a chunk and discard its results."""
        if self._lib.luaL_loadstring(self._state, code.encode("utf-8")) != LUA_OK:
            self._error()
        if self._lib.lua_pcallk(self._state, 0, 0, 0, 0, None) != LUA_OK:
            self._error()

    def eval(self, code: str):
        """Run a chunk that returns a value (`return ...`) and give its first result."""
        if self._lib.luaL_loadstring(self._state, code.encode("utf-8")) != LUA_OK:
            self._error()
        if self._lib.lua_pcallk(self._state, 0, 1, 0, 0, None) != LUA_OK:
            self._error()
        return self._result()

    def call(self, name: str, *args):
        """Call the global function `name`; arguments are str, int, bool or None."""
        lib, st = self._lib, self._state
        if lib.lua_getglobal(st, name.encode()) == LUA_TNIL:
            lib.lua_settop(st, 0)
            raise LuaError(f"no global function {name}")
        for arg in args:
            if arg is None:
                lib.lua_pushnil(st)
            elif isinstance(arg, bool):
                lib.lua_pushboolean(st, 1 if arg else 0)
            elif isinstance(arg, int):
                lib.lua_pushinteger(st, arg)
            elif isinstance(arg, str):
                data = arg.encode("utf-8")
                lib.lua_pushlstring(st, data, len(data))
            else:
                lib.lua_settop(st, 0)
                raise TypeError(f"cannot pass {type(arg).__name__} to Lua; use eval() with literal()")
        if lib.lua_pcallk(st, len(args), 1, 0, 0, None) != LUA_OK:
            self._error()
        return self._result()


def literal(value) -> str:
    """Lua source for a Python None / bool / int / float / str / list / dict. Strings use
    decimal byte escapes, so any content (NUL, quotes, newlines) survives."""
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return '"' + "".join(f"\\{b:03d}" for b in value.encode("utf-8")) + '"'
    if isinstance(value, (list, tuple)):
        return "{" + ",".join(literal(v) for v in value) + "}"
    if isinstance(value, dict):
        return "{" + ",".join(f"[{literal(k)}]={literal(v)}" for k, v in value.items() if v is not None) + "}"
    raise TypeError(f"no Lua literal for {type(value).__name__}")


# ---------------------------------------------------------------- the Mac source

def _git(*args):
    return subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, timeout=30)


@functools.lru_cache(maxsize=None)
def commit_available(commit: str = MAC_COMMIT) -> bool:
    try:
        return _git("cat-file", "-e", f"{commit}:{MAC_FILE}").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@functools.lru_cache(maxsize=None)
def mac_source(commit: str = MAC_COMMIT) -> tuple:
    """The lines of hammerspoon/init.lua at `commit` (index 0 is line 1)."""
    result = _git("show", f"{commit}:{MAC_FILE}")
    if result.returncode != 0:
        raise LuaError(f"git show {commit}:{MAC_FILE} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return tuple(result.stdout.decode("utf-8").split("\n"))


def mac_lines(first: int, last: int, expect_start: str = "", commit: str = MAC_COMMIT) -> str:
    """Lines first..last (1-based, inclusive). `expect_start` guards against a moved range."""
    lines = mac_source(commit)
    if expect_start and not lines[first - 1].lstrip().startswith(expect_start):
        raise LuaError(f"M:{first} is {lines[first - 1]!r}, expected it to start with {expect_start!r}")
    return "\n".join(lines[first - 1:last])


def text_chunk(commit: str = MAC_COMMIT) -> str:
    """Lua source of the text functions (HALLUCINATIONS, normalizeText, NO_CAPITALIZE_APPS,
    postProcess, isHallucination, normalizeApiLang, joinApiText, stripTimestamps,
    curlErrorMessage) followed by assignments that export them as globals."""
    parts = [mac_lines(first, last, start, commit) for first, last, start in LINES.values()]
    exports = "\n".join(f"_G.{name} = {name}" for name in TEXT_EXPORTS)
    return "\n".join(parts) + "\n" + exports + "\n"


def text_state(commit: str = MAC_COMMIT) -> LuaState:
    state = LuaState()
    state.load(text_chunk(commit))
    return state


def lang_table(commit: str = MAC_COMMIT) -> dict:
    """The name -> code pairs of normalizeApiLang's table, read from the Lua source."""
    body = mac_lines(*LINES["normalizeApiLang"][:2], commit=commit)
    pairs = re.findall(r'(?:\["([^"]+)"\]|(\w+))\s*=\s*"(\w+)"', body)
    return {(quoted or bare): code for quoted, bare, code in pairs}
