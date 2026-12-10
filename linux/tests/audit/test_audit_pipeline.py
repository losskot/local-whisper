"""Independent audit of the streaming pipeline (SPEC 5.4, 5.5) against the upstream Lua.

`streamCheckAndDispatch` (M:2126-2150) is cut out of the Mac source and run in liblua5.3 with
stubs for its collaborators; the Python `PipelineManager.stream_check_and_dispatch` runs over real
chunk files whose RMS is chosen by their (constant) sample value. Both see the same chunk counts
tick by tick and must dispatch the same segments.
"""

import asyncio
import random
import re
import struct
import wave

import pytest

from localwhisper import paths
from localwhisper.pipeline import PipelineManager
from localwhisper.providers import Backend, Provider, Result
from localwhisper.wavutil import chunk_files, read_wav, write_wav
from tests.audit.rigs import log_text, until
from tests.oracle.test_split_oracle import lua_function, lua_number, mac_source, run_lua  # noqa: F401 (fixture)

pytestmark = pytest.mark.oracle


def lua_stream(source, values, ticks):
    """Dispatches of the Lua function over `ticks` (the number of chunk files at each poll)."""
    code = "\n".join([
        "local RMS = {%s}" % ",".join(lua_number(v) for v in values),
        "local LOGS = {}",
        "local function log(s) LOGS[#LOGS + 1] = s end",
        'local function getWavRMS(p) return RMS[tonumber(p:match("^c(%d+)$"))] end',
        "local FINAL_SEGMENT_SECS = 55",
        lua_function(source, "splitAtSilence"),
        "local NFILES = 0",
        "local function getChunkFiles(dir) local t = {} for i = 1, NFILES do t[i] = 'c' .. i end return t end",
        "local isRecording = true",
        "local pipe = {dir = 'd', nextChunk = 1, nextSeg = 1, gen = 1}",
        "local OUT = {}",
        "local function dispatchSegment(segN, group, job) OUT[#OUT + 1] = segN .. ':' .. #group .. ':' ..",
        "  group[1]:sub(2) .. '-' .. group[#group]:sub(2) end",
        lua_function(source, "streamCheckAndDispatch"),
        "local ticks = {%s}" % ",".join(str(t) for t in ticks),
        "for _, n in ipairs(ticks) do NFILES = n; streamCheckAndDispatch(); OUT[#OUT + 1] = 'tick' .. n .. '@' .. pipe.nextChunk .. '/' .. pipe.nextSeg end",
        "return table.concat(OUT, ',')",
    ])
    return run_lua(code)


class _Quiet(Provider):
    name, remote = "local", False

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        return Result("x", "en")


def py_stream(values, ticks):
    """The same polls on the real PipelineManager over real chunk files."""
    async def body():
        pm = PipelineManager(backend_factory=lambda job: Backend([_Quiet()], gen=job.gen), poll_secs=999, recover=False)
        job = pm.start_job()
        out = []
        pm.dispatch_segment = lambda seg, group, job=None: out.append(
            "%d:%d:%s-%s" % (seg, len(group), int(re.search(r"chunk_(\d+)", group[0]).group(1)) + 1,
                             int(re.search(r"chunk_(\d+)", group[-1]).group(1)) + 1))
        written = 0
        for n in ticks:
            for i in range(written, n):
                write_wav(job.dir / ("chunk_%03d.wav" % i), [int(values[i])] * 40)
            written = max(written, n)
            pm.stream_check_and_dispatch(job)
            out.append("tick%d@%d/%d" % (n, job.next_chunk, job.next_seg))
        return ",".join(out)
    return asyncio.run(body())


def test_streaming_dispatch_agrees_with_the_lua_tick_by_tick(mac_source):
    rng = random.Random(55)
    dispatched = 0
    for case in range(60):
        n = rng.randint(50, 190)
        mode = case % 4
        if mode == 0:
            values = [rng.randrange(0, 3000) for _ in range(n)]
        elif mode == 1:
            values = [rng.choice((10, 120, 299)) if rng.random() < 0.08 else 1000 for _ in range(n)]
        elif mode == 2:
            values = [rng.choice((300, 301, 299)) for _ in range(n)]
        else:
            values = [1000] * n
        ticks = sorted(rng.sample(range(40, n + 1), min(6, n - 39))) + [n]
        expected = lua_stream(mac_source, values, ticks)
        assert py_stream(values, ticks) == expected, (case, ticks, values)
        dispatched += len(re.findall(r"\d+:\d+:\d+-\d+", expected))
    assert dispatched > 20


@pytest.mark.parametrize("files,expect_dispatch", [(56, False), (57, True)])
def test_the_boundary_is_strictly_more_than_55_unclaimed_chunks_without_the_newest(files, expect_dispatch):
    """SPEC 5.4: candidates = all but the newest; at exactly 55 nothing goes out."""
    out = py_stream([1000] * files, [files])
    assert (":55:1-55" in out) is expect_dispatch, out


def test_one_segment_per_tick_even_with_two_segments_worth_of_audio():
    out = py_stream([1000] * 140, [140]).split(",")
    assert out[0] == "1:55:1-55" and out[1] == "tick140@56/2"


# ------------------------------------------------------------------ SPEC 5.5/5.6: every chunk exactly once, in order

class _Capture(Provider):
    name, remote = "local", False

    def __init__(self):
        self.segments = {}

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        seg = int(re.search(r"seg (\d+)", label).group(1))
        data = read_wav(wav)
        self.segments[seg] = struct.unpack("<%dh" % (len(data.pcm) // 2), data.pcm)
        return Result("seg%d" % seg, "en")


def test_streamed_segments_plus_the_tail_cover_every_chunk_once_in_order(run):
    async def body():
        cap = _Capture()
        inserted = []
        pm = PipelineManager(backend_factory=lambda job: Backend([cap], gen=job.gen), poll_secs=999, recover=False,
                             insert=lambda text, lang, target: inserted.append(text),
                             busy=lambda: False, recording=lambda: True)
        job = pm.start_job()
        total = 131
        written = 0
        for tick in (57, 100, 125):
            for i in range(written, tick):
                write_wav(job.dir / ("chunk_%03d.wav" % i), [i + 1] * 16)
            written = tick
            pm.stream_check_and_dispatch(job)
            await asyncio.sleep(0.05)
        for i in range(written, total):
            write_wav(job.dir / ("chunk_%03d.wav" % i), [i + 1] * 16)
        pm.finalize(job)
        await until(lambda: inserted, 5)
        seen = []
        for seg in sorted(cap.segments):
            seen.extend(cap.segments[seg])
        expect = [v for i in range(total) for v in [i + 1] * 16]
        assert seen == expect, (sorted(cap.segments), len(seen), len(expect))
        assert len(inserted) == 1 and inserted[0].startswith("seg1 seg2")
    run(body())


def test_a_single_unclaimed_chunk_after_a_streamed_segment_is_dropped_like_the_mac(run):
    """SPEC 5.5: `#remaining >= 2` gates the tail, so with one unclaimed chunk and a streamed segment
    the last second of speech is never transcribed. Upstream behaviour, kept; recorded as a finding."""
    async def body():
        cap = _Capture()
        inserted = []
        pm = PipelineManager(backend_factory=lambda job: Backend([cap], gen=job.gen), poll_secs=999, recover=False,
                             insert=lambda text, lang, target: inserted.append(text),
                             busy=lambda: False, recording=lambda: True)
        job = pm.start_job()
        for i in range(57):
            write_wav(job.dir / ("chunk_%03d.wav" % i), [i + 1] * 16)
        assert pm.stream_check_and_dispatch(job) == 1          # 55 chunks claimed, 2 left
        (job.dir / "chunk_056.wav").unlink()                   # exactly one chunk is left unclaimed
        pm.finalize(job)
        await until(lambda: inserted, 5)
        assert sorted(cap.segments) == [1] and len(cap.segments[1]) == 55 * 16
        assert "final: dispatching tail" not in log_text()
    run(body())


# ------------------------------------------------------------------ SPEC 6.1: the chain only ever moves down, one step per failed stage

from localwhisper.netutil import ProviderError  # noqa: E402


class _Stage(Provider):
    def __init__(self, name, fail=None, remote=True, gate=None):
        self.name, self.remote, self.fail, self.gate = name, remote, fail, gate
        self.calls = 0

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise ProviderError("network", self.fail)
        return Result("from " + self.name, "en")


def test_concurrent_failures_of_the_first_stage_move_the_chain_down_exactly_one_step(run):
    async def body():
        gate = asyncio.Event()
        lan, azure, local = _Stage("lan", fail="boom", gate=gate), _Stage("azure"), _Stage("local", remote=False)
        backend = Backend([lan, azure, local], gen=1)
        backend.start_probe()
        await asyncio.sleep(0.05)
        tasks = [asyncio.ensure_future(backend.transcribe("x.wav", "en", "", seg=n)) for n in (1, 2, 3)]
        await asyncio.sleep(0.05)
        gate.set()
        results = await asyncio.gather(*tasks)
        assert [r.text for r in results] == ["from azure"] * 3
        assert (lan.calls, azure.calls, local.calls) == (3, 3, 0)        # nobody skipped Azure and fell to local
        assert backend.name == "azure"
        # a later segment goes straight to the stage reached and never probes again
        again = await backend.transcribe("x.wav", "en", "", seg=4)
        assert again.text == "from azure" and lan.calls == 3 and backend.probe_count == 1
    run(body())


def test_a_late_failure_of_an_earlier_stage_cannot_move_the_chain_back_up(run):
    async def body():
        gate = asyncio.Event()
        lan = _Stage("lan", fail="late", gate=gate)
        azure = _Stage("azure", fail="down")
        local = _Stage("local", remote=False)
        backend = Backend([lan, azure, local], gen=1)
        backend.start_probe()
        await asyncio.sleep(0.05)
        slow = asyncio.ensure_future(backend.transcribe("x.wav", "en", "", seg=1))      # stuck at lan
        await asyncio.sleep(0.02)
        backend.index = 1                                                                   # another segment moved it to azure
        quick = await backend.transcribe("x.wav", "en", "", seg=2)                          # azure fails -> local
        assert quick.text == "from local" and backend.name == "local"
        gate.set()
        late = await slow                                                                   # lan fails late; chain must stay on local
        assert backend.name == "local"
        assert late.text == "from local"                                                    # re-run through the stage now chosen
    run(body())


def test_a_failing_last_stage_leaves_the_segment_empty_and_never_raises(run):
    async def body():
        backend = Backend([_Stage("lan", fail="a"), _Stage("local", fail="b", remote=False)], gen=1)
        backend.start_probe()
        result = await backend.transcribe("x.wav", "en", "", seg=1)
        assert result == Result("", None)
    run(body())
