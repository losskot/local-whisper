"""Differential test: wavutil against the upstream Lua (ARCHITECTURE 9.2).

`git show 6321b2c:hammerspoon/init.lua` supplies getChunkFiles (M:417-436), getWavRMS
(M:440-457) and splitAtSilence (M:463-496), which run in the system liblua5.3 through ctypes.
The Python functions must agree on group boundaries, log lines, RMS values and chunk order.

The Lua loader is local to this file (a few lines of ctypes), so the test does not depend on
any shared oracle module.
"""

import ctypes
import functools
import math
import random
import subprocess
from pathlib import Path

import pytest

from localwhisper.wavutil import chunk_files, split_at_silence, wav_rms

pytestmark = pytest.mark.oracle

COMMIT = "6321b2c"
REPO = Path(__file__).resolve().parents[3]


# ------------------------------------------------------------------ Lua access

@functools.cache
def _lua():
    lib = ctypes.CDLL("liblua5.3.so.0")
    lib.luaL_newstate.restype = ctypes.c_void_p
    lib.luaL_openlibs.argtypes = [ctypes.c_void_p]
    lib.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.luaL_loadstring.restype = ctypes.c_int
    lib.lua_pcallk.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long,
                               ctypes.c_void_p]
    lib.lua_pcallk.restype = ctypes.c_int
    lib.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
    lib.lua_tolstring.restype = ctypes.c_char_p
    lib.lua_close.argtypes = [ctypes.c_void_p]
    return lib


def run_lua(code):
    """Run a chunk of Lua that returns a string; raise RuntimeError with Lua's message on failure."""
    lib = _lua()
    state = lib.luaL_newstate()
    lib.luaL_openlibs(state)
    try:
        if lib.luaL_loadstring(state, code.encode()) != 0 or lib.lua_pcallk(state, 0, 1, 0, 0, None) != 0:
            raise RuntimeError(lib.lua_tolstring(state, -1, None).decode("utf-8", "replace"))
        return lib.lua_tolstring(state, -1, None).decode("utf-8", "surrogateescape")
    finally:
        lib.lua_close(state)


@pytest.fixture(scope="module")
def mac_source():
    done = subprocess.run(["git", "-C", str(REPO), "show", COMMIT + ":hammerspoon/init.lua"],
                          capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip("upstream commit %s is not available: %s" % (COMMIT, done.stderr.strip()))
    return done.stdout


def lua_function(source, name):
    """The text of `local function <name>(...)` up to its closing `end` at column 0."""
    lines = source.split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith("local function %s(" % name))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "end")
    return "\n".join(lines[start:end + 1])


def lua_string(text):
    return '"' + "".join("\\x%02x" % b for b in text.encode("utf-8", "surrogateescape")) + '"'


def lua_number(value):
    if value == math.inf:
        return "math.huge"
    return repr(value)


# ------------------------------------------------------------------ splitAtSilence

def lua_split(source, values, max_secs, lookback):
    """Groups as 'count:first-last' and the log lines, from the upstream function."""
    code = "\n".join([
        "local RMS = {%s}" % ",".join(lua_number(v) for v in values),
        "local LOGS = {}",
        "local function log(s) LOGS[#LOGS + 1] = s end",
        'local function getWavRMS(p) return RMS[tonumber(p:match("^c(%d+)$"))] end',
        lua_function(source, "splitAtSilence"),
        "local chunks = {}",
        'for i = 1, %d do chunks[i] = "c" .. i end' % len(values),
        "local groups = splitAtSilence(chunks, %d, %d)" % (max_secs, lookback),
        "local out = {}",
        'for _, g in ipairs(groups) do out[#out + 1] = #g .. ":" .. g[1]:sub(2) .. "-" .. g[#g]:sub(2) end',
        'return table.concat(out, ",") .. "|" .. table.concat(LOGS, ";")',
    ])
    groups, _, logs = run_lua(code).partition("|")
    return groups, logs


def py_split(values, max_secs, lookback):
    chunks = ["c%d" % i for i in range(1, len(values) + 1)]
    logs = []
    groups = split_at_silence(chunks, max_secs, lookback, rms=lambda c: values[int(c[1:]) - 1], log=logs.append)
    shape = ",".join("%d:%s-%s" % (len(g), g[0][1:], g[-1][1:]) for g in groups)
    return shape, ";".join(logs)


def random_rms(rng, n):
    mode = rng.randrange(7)
    if mode == 0:
        return [rng.randrange(0, 3000) for _ in range(n)]
    if mode == 1:    # mostly loud with a few quiet dips
        return [rng.choice((10, 120, 299)) if rng.random() < 0.06 else 1000 for _ in range(n)]
    if mode == 2:    # ties everywhere
        return [rng.choice((500, 1000)) for _ in range(n)]
    if mode == 3:    # unmeasurable chunks
        return [math.inf if rng.random() < 0.3 else rng.randrange(0, 2000) for _ in range(n)]
    if mode == 4:    # around the early-exit threshold
        return [rng.choice((299, 300, 301, 299.5, 300.0)) for _ in range(n)]
    if mode == 5:    # fractional values
        return [round(rng.uniform(0, 1500), rng.randrange(0, 4)) for _ in range(n)]
    return [rng.choice((0, 1, 5, 100, 300, 450, 1000, 32767)) for _ in range(n)]


def test_split_agrees_with_lua_for_every_chunk_count_up_to_250(mac_source):
    rng = random.Random(250)
    cuts = 0
    for n in range(1, 251):
        values = random_rms(rng, n)
        expected = lua_split(mac_source, values, 55, 8)
        assert py_split(values, 55, 8) == expected, (n, values)
        cuts += expected[1].count("split:")
    assert cuts > 250  # the vectors do exercise cuts


def test_split_agrees_with_lua_on_500_random_vectors_and_windows(mac_source):
    rng = random.Random(20261210)
    cuts = 0
    for _ in range(500):
        n = rng.randint(1, 250)
        values = random_rms(rng, n)
        max_secs = rng.choice((55, 55, 55, 1, 2, 3, 7, 20, 60, 100, 249))
        lookback = rng.choice((8, 8, 8, 0, 1, 3, 20, 100))
        expected = lua_split(mac_source, values, max_secs, lookback)
        assert py_split(values, max_secs, lookback) == expected, (n, max_secs, lookback, values)
        cuts += expected[1].count("split:")
    assert cuts > 500


# ------------------------------------------------------------------ getWavRMS

def test_wav_rms_agrees_with_lua_on_random_files(mac_source, tmp_path):
    rng = random.Random(44)
    paths = []
    for i in range(120):
        header = bytes(rng.randrange(256) for _ in range(rng.choice((44, 44, 44, 0, 10, 43, 45))))
        size = rng.choice((0, 1, 2, 3, 4, 5, 100, 1001, 32000))
        mode = rng.randrange(3)
        if mode == 0:
            body = bytes(rng.randrange(256) for _ in range(size))
        elif mode == 1:
            body = bytes([0, 0x80]) * (size // 2)       # -32768 samples
        else:
            body = bytes([0xff, 0x7f]) * (size // 2)    # +32767 samples
        path = tmp_path / ("w%d.wav" % i)
        path.write_bytes(header + body)
        paths.append(path)
    paths.append(tmp_path / "missing.wav")
    func = lua_function(mac_source, "getWavRMS")
    for path in paths:
        code = func + '\nreturn string.format("%%.17g", getWavRMS(%s))' % lua_string(str(path))
        assert "%.17g" % wav_rms(path) == run_lua(code), path.name


# ------------------------------------------------------------------ getChunkFiles

def random_chunk_name(rng):
    kind = rng.randrange(14)
    if kind < 7:
        return "chunk_%0*d.wav" % (rng.randint(1, 5), rng.randint(0, 1200))
    return rng.choice((
        "chunk_abc.wav", "chunk_.wav", "chunk_1_chunk_2.wav", "chunk_%d.wav.part" % rng.randint(0, 99),
        "xchunk_%d.wav" % rng.randint(0, 99), "chunk_%d.WAV" % rng.randint(0, 99), "chunk_%d.wavx" % rng.randint(0, 99),
        "chunk_٣.wav", "chunk_ü%d.wav" % rng.randint(0, 99), "seg_%d.wav" % rng.randint(0, 99),
        "chunk_%d.wav" % rng.randint(0, 20), "chunk_0%d.wav" % rng.randint(0, 20),
    ))


def test_chunk_files_order_agrees_with_lua(mac_source, tmp_path):
    rng = random.Random(999)
    func = lua_function(mac_source, "getChunkFiles")
    for case in range(150):
        names = sorted({random_chunk_name(rng) for _ in range(rng.randint(1, 40))})
        directory = tmp_path / ("d%d" % case)
        directory.mkdir()
        for name in names:
            (directory / name).write_bytes(b"")
        listing = list(names)
        rng.shuffle(listing)    # Lua gets its own order; the sort must not depend on it
        code = "\n".join([
            "hs = {fs = {dir = function(d) local i = 0; local names = {%s}; "
            "return function() i = i + 1; return names[i] end, d end}}" % ",".join(lua_string(n) for n in listing),
            func,
            'local out = {}',
            'for _, p in ipairs(getChunkFiles("d")) do out[#out + 1] = (p:gsub(".", function(c) '
            'return string.format("%02x", c:byte()) end)) end',
            'return table.concat(out, ",")',
        ])
        lua_order = [bytes.fromhex(h).decode("utf-8") for h in run_lua(code).split(",") if h]
        assert [Path(p).name for p in chunk_files(directory)] == [p[len("d/"):] for p in lua_order], names
