"""wavutil: chunk order, RMS, silence-aware split (SPEC 5.1, 5.2, Appendix C), concat, writer."""

import array
import math
import re
import struct
import wave
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.wavutil import (
    chunk_files, concat_wavs, read_wav, split_at_silence, wav_rms, write_wav,
)

AUDIO = Path(__file__).resolve().parents[1] / "audio"


def touch(directory, *names):
    for name in names:
        (directory / name).write_bytes(b"")


def names(paths_):
    return [Path(p).name for p in paths_]


def pcm_file(path, samples, rate=16000):
    write_wav(path, samples, rate)
    return str(path)


def raw_wav(fmt_extra=b"", data=b"", declared=None, rate=16000, channels=1, bits=16, tag=1):
    """A hand-built WAV: `fmt_extra` is inserted as extra chunks between fmt and data."""
    align = channels * bits // 8
    fmt = struct.pack("<HHIIHH", tag, channels, rate, rate * align, align, bits)
    size = len(data) if declared is None else declared
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + fmt_extra + b"data" + struct.pack("<I", size) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


# ------------------------------------------------------------------ chunk_files

def test_chunk_files_numeric_order_across_the_999_1000_boundary(tmp_path):
    touch(tmp_path, "chunk_1000.wav", "chunk_999.wav", "chunk_000.wav", "chunk_010.wav",
          "chunk_1001.wav", "chunk_100.wav")
    assert names(chunk_files(tmp_path)) == [
        "chunk_000.wav", "chunk_010.wav", "chunk_100.wav", "chunk_999.wav",
        "chunk_1000.wav", "chunk_1001.wav"]
    assert sorted(names(chunk_files(tmp_path))) != names(chunk_files(tmp_path))  # a string sort would differ


def test_chunk_files_ignores_part_files_and_other_names(tmp_path):
    touch(tmp_path, "chunk_000.wav.part", "chunk_001.wav", "seg_1.wav", "xchunk_2.wav",
          "chunk_003.WAV", "chunk_004.wavx", "notes.txt")
    (tmp_path / "chunk_005.wav.d").mkdir()
    assert names(chunk_files(tmp_path)) == ["chunk_001.wav"]


def test_chunk_files_returns_paths_inside_the_directory(tmp_path):
    touch(tmp_path, "chunk_000.wav")
    assert chunk_files(tmp_path) == [str(tmp_path / "chunk_000.wav")]
    assert chunk_files(str(tmp_path)) == [str(tmp_path / "chunk_000.wav")]


def test_chunk_files_ties_go_by_path_and_non_numeric_sorts_first(tmp_path):
    touch(tmp_path, "chunk_7.wav", "chunk_007.wav", "chunk_abc.wav", "chunk_1.wav")
    assert names(chunk_files(tmp_path)) == ["chunk_abc.wav", "chunk_1.wav", "chunk_007.wav", "chunk_7.wav"]


def test_chunk_files_missing_directory_or_a_file_gives_empty_list(tmp_path):
    assert chunk_files(tmp_path / "nope") == []
    touch(tmp_path, "plain")
    assert chunk_files(tmp_path / "plain") == []
    assert chunk_files(tmp_path) == []


# ------------------------------------------------------------------ wav_rms

def test_rms_of_silence_is_zero(tmp_path):
    assert wav_rms(pcm_file(tmp_path / "s.wav", [0] * 16000)) == 0


def test_rms_of_full_scale_square_wave(tmp_path):
    square = [32767, -32767] * 8000
    assert wav_rms(pcm_file(tmp_path / "q.wav", square)) == pytest.approx(32767)
    asym = [32767, -32768] * 8000
    assert wav_rms(pcm_file(tmp_path / "a.wav", asym)) == pytest.approx(32767.5, abs=0.01)


def test_rms_of_known_signals(tmp_path):
    assert wav_rms(pcm_file(tmp_path / "c.wav", [3] * 100)) == 3.0
    assert wav_rms(pcm_file(tmp_path / "n.wav", [-4] * 100)) == 4.0
    sine = [round(1000 * math.sin(2 * math.pi * k / 100)) for k in range(1000)]
    assert wav_rms(pcm_file(tmp_path / "s.wav", sine)) == pytest.approx(1000 / math.sqrt(2), rel=1e-3)


def test_rms_skips_exactly_44_header_bytes(tmp_path):
    path = tmp_path / "h.wav"
    path.write_bytes(b"\xff" * 44 + struct.pack("<hh", 6, -8))
    assert wav_rms(path) == pytest.approx(math.sqrt((36 + 64) / 2))


def test_rms_ignores_a_trailing_odd_byte(tmp_path):
    path = tmp_path / "o.wav"
    path.write_bytes(b"\0" * 44 + struct.pack("<hh", 5, 5) + b"\x7f")
    assert wav_rms(path) == 5.0


def test_rms_unmeasurable_files_are_infinite(tmp_path):
    assert wav_rms(tmp_path / "missing.wav") == math.inf
    (tmp_path / "empty.wav").write_bytes(b"")
    assert wav_rms(tmp_path / "empty.wav") == math.inf
    (tmp_path / "short.wav").write_bytes(b"\0" * 10)
    assert wav_rms(tmp_path / "short.wav") == math.inf
    (tmp_path / "header_only.wav").write_bytes(b"\0" * 44)
    assert wav_rms(tmp_path / "header_only.wav") == math.inf
    (tmp_path / "one_byte.wav").write_bytes(b"\0" * 44 + b"\x05")
    assert wav_rms(tmp_path / "one_byte.wav") == math.inf
    assert wav_rms(tmp_path) == math.inf  # a directory


def test_rms_of_real_test_audio_is_finite_and_ordered():
    speech = wav_rms(AUDIO / "en_hello.wav")
    silence = wav_rms(AUDIO / "silence_5s.wav")
    assert math.isfinite(speech) and speech > 300
    assert silence < 300


# ------------------------------------------------------------------ split_at_silence

def make_rms(overrides, default=1000):
    return lambda chunk: overrides.get(int(chunk[1:]), default)


def run_split(n, overrides=None, default=1000, max_secs=55, lookback=8):
    chunks = ["c%d" % i for i in range(1, n + 1)]
    logs = []
    groups = split_at_silence(chunks, max_secs, lookback, rms=make_rms(overrides or {}, default), log=logs.append)
    return groups, logs


def shape(groups):
    """The `count[first..last]` notation of SPEC Appendix C."""
    return ["%d[%s..%s]" % (len(g), g[0], g[-1]) for g in groups]


def cut(chunk, rms, hard):
    return "split: seg ends at chunk %d (RMS=%d, hard=%d)" % (chunk, rms, hard)


APPENDIX_C = [
    pytest.param(dict(n=120), ["55[c1..c55]", "55[c56..c110]", "10[c111..c120]"],
                 [cut(55, 1000, 55), cut(110, 1000, 110)], id="all-1000"),
    pytest.param(dict(n=120, o={50: 100}), ["50[c1..c50]", "55[c51..c105]", "15[c106..c120]"],
                 [cut(50, 100, 55), cut(105, 1000, 105)], id="c50=100"),
    pytest.param(dict(n=120, o={50: 450, 53: 300}), ["53[c1..c53]", "55[c54..c108]", "12[c109..c120]"],
                 [cut(53, 300, 55), cut(108, 1000, 108)], id="c50=450,c53=300"),
    pytest.param(dict(n=120, o={40: 10}), ["55[c1..c55]", "55[c56..c110]", "10[c111..c120]"],
                 [cut(55, 1000, 55), cut(110, 1000, 110)], id="c40=10-outside-window"),
    pytest.param(dict(n=55), ["55[c1..c55]"], [], id="N=55"),
    pytest.param(dict(n=56), ["55[c1..c55]", "1[c56..c56]"], [cut(55, 1000, 55)], id="N=56"),
    pytest.param(dict(n=60, o={30: 5}), ["55[c1..c55]", "5[c56..c60]"], [cut(55, 1000, 55)],
                 id="N=60,c30=5-before-halfway"),
    pytest.param(dict(n=200, o={52: 50, 107: 20, 160: 1}),
                 ["52[c1..c52]", "55[c53..c107]", "53[c108..c160]", "40[c161..c200]"],
                 [cut(52, 50, 55), cut(107, 20, 107), cut(160, 1, 162)], id="N=200"),
    pytest.param(dict(n=30, o={15: 10}, max_secs=20), ["15[c1..c15]", "15[c16..c30]"], [cut(15, 10, 20)],
                 id="N=30,max=20"),
    pytest.param(dict(n=120, o={50: 100, 49: 100}), ["50[c1..c50]", "55[c51..c105]", "15[c106..c120]"],
                 [cut(50, 100, 55), cut(105, 1000, 105)], id="tie-first-from-hard-end-wins"),
    pytest.param(dict(n=120, o={52: 400, 51: 350}, default=500), ["51[c1..c51]", "55[c52..c106]", "14[c107..c120]"],
                 [cut(51, 350, 55), cut(106, 500, 106)], id="every-500,c52=400,c51=350"),
]


@pytest.mark.parametrize("case,groups,logs", APPENDIX_C)
def test_split_matches_appendix_c(case, groups, logs):
    got, got_logs = run_split(case["n"], case.get("o"), case.get("default", 1000), case.get("max_secs", 55))
    assert shape(got) == groups
    assert got_logs == logs


def test_plan_acceptance_vector():
    groups, _ = run_split(120, {50: 100})
    assert [len(g) for g in groups] == [50, 55, 15]


def test_split_with_nothing_to_split():
    assert run_split(0) == ([], [])
    groups, logs = run_split(1)
    assert shape(groups) == ["1[c1..c1]"] and logs == []


def test_split_covers_every_chunk_once_in_order():
    overrides = {k: (k * 37) % 900 for k in range(1, 251)}
    groups, _ = run_split(250, overrides)
    assert [c for g in groups for c in g] == ["c%d" % i for i in range(1, 251)]
    assert all(1 <= len(g) <= 55 for g in groups)


def test_split_stops_scanning_at_the_first_near_silent_chunk():
    asked = []
    chunks = ["c%d" % i for i in range(1, 121)]

    def rms(chunk):
        asked.append(int(chunk[1:]))
        return 10 if chunk == "c53" else 1000

    split_at_silence(chunks, 55, 8, rms=rms, log=lambda m: None)
    first_window = [k for k in asked if k <= 55]
    assert first_window == [55, 54, 53]


def test_split_scan_window_is_the_last_lookback_chunks():
    asked = []

    def rms(chunk):
        asked.append(int(chunk[1:]))
        return 1000

    split_at_silence(["c%d" % i for i in range(1, 70)], 55, 8, rms=rms, log=lambda m: None)
    assert asked == [55, 54, 53, 52, 51, 50, 49, 48]
    asked.clear()
    split_at_silence(["c%d" % i for i in range(1, 70)], 55, 100, rms=rms, log=lambda m: None)
    assert asked == list(range(55, 27, -1))  # never earlier than halfway: 1 + 27 = 28


def test_split_with_unmeasurable_chunks_cuts_at_the_hard_end_and_logs_inf():
    groups, logs = run_split(70, default=math.inf)
    assert shape(groups) == ["55[c1..c55]", "15[c56..c70]"]
    assert logs == ["split: seg ends at chunk 55 (RMS=inf, hard=55)"]


def test_split_logs_the_floor_of_a_fractional_rms():
    _, logs = run_split(70, {52: 123.99})
    assert logs == [cut(52, 123, 55)]


def test_split_returns_copies_and_does_not_touch_the_input():
    chunks = ["c%d" % i for i in range(1, 11)]
    groups = split_at_silence(chunks, 55, rms=lambda c: 1, log=lambda m: None)
    assert groups == [chunks] and groups[0] is not chunks


def test_split_rejects_a_window_that_could_never_advance():
    with pytest.raises(ValueError):
        split_at_silence(["a", "b"], 0, rms=lambda c: 1, log=lambda m: None)


def test_split_default_logger_writes_the_log_file():
    chunks = ["c%d" % i for i in range(1, 60)]
    split_at_silence(chunks, 55, 8, rms=lambda c: 1000)
    text = paths.log_file().read_text()
    assert re.search(r"^\[\d\d:\d\d:\d\d\] split: seg ends at chunk 55 \(RMS=1000, hard=55\)$", text, re.M)


def test_split_on_real_chunk_files_with_the_default_rms(tmp_path):
    """chunk_files + wav_rms + split_at_silence together, with the quiet chunk found on disk."""
    loud, quiet = [8000, -8000] * 50, [20, -20] * 50
    for i in range(30):
        write_wav(tmp_path / ("chunk_%03d.wav" % i), quiet if i == 6 else loud)
    chunks = chunk_files(tmp_path)
    logs = []
    groups = split_at_silence(chunks, 10, 8, log=logs.append)
    assert [len(g) for g in groups] == [7, 10, 10, 3]
    assert names(groups[0])[-1] == "chunk_006.wav"
    assert logs[0] == cut(7, 20, 10)


# ------------------------------------------------------------------ write_wav and read_wav

def test_write_wav_produces_a_playable_mono_16bit_file(tmp_path):
    path = tmp_path / "w.wav"
    assert write_wav(path, [0, 1, -1, 32767, -32768]) == 5
    with wave.open(str(path)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 16000, 5)
        assert struct.unpack("<5h", w.readframes(5)) == (0, 1, -1, 32767, -32768)
    assert path.stat().st_size == 44 + 10
    assert not (tmp_path / "w.wav.part").exists()


def test_write_wav_rate_and_input_kinds(tmp_path):
    write_wav(tmp_path / "r.wav", array.array("h", [1, 2, 3]), rate=8000)
    with wave.open(str(tmp_path / "r.wav")) as w:
        assert w.getframerate() == 8000 and w.getnframes() == 3
    write_wav(tmp_path / "b.wav", struct.pack("<3h", 7, 8, 9))
    with wave.open(str(tmp_path / "b.wav")) as w:
        assert struct.unpack("<3h", w.readframes(3)) == (7, 8, 9)
    write_wav(tmp_path / "e.wav", [])
    with wave.open(str(tmp_path / "e.wav")) as w:
        assert w.getnframes() == 0


def test_write_wav_clips_and_rounds_numbers(tmp_path):
    write_wav(tmp_path / "c.wav", [40000, -40000, 2.6, -2.4, 0.4])
    with wave.open(str(tmp_path / "c.wav")) as w:
        assert struct.unpack("<5h", w.readframes(5)) == (32767, -32768, 3, -2, 0)


def test_write_wav_rejects_an_odd_byte_count_and_leaves_nothing(tmp_path):
    target = tmp_path / "out"
    target.mkdir()
    with pytest.raises(ValueError):
        write_wav(target / "x.wav", b"\0\0\0")
    assert list(target.iterdir()) == []


def test_write_wav_replaces_an_existing_file(tmp_path):
    path = tmp_path / "w.wav"
    write_wav(path, [1] * 10)
    write_wav(path, [2] * 4)
    assert read_wav(path).frames == 4


def test_read_wav_of_the_recorded_test_audio():
    wav = read_wav(AUDIO / "en_hello.wav")
    assert (wav.channels, wav.rate, wav.bits, wav.frames) == (1, 16000, 16, 55914)


# ------------------------------------------------------------------ concat_wavs

def test_concat_output_length_is_the_sum_and_plays_through_wave(tmp_path):
    parts = [pcm_file(tmp_path / ("p%d.wav" % i), [i + 1] * n) for i, n in enumerate((16000, 16000, 12345))]
    out = tmp_path / "out.wav"
    assert concat_wavs(parts, out) == 16000 + 16000 + 12345
    with wave.open(str(out)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 16000)
        assert w.getnframes() == 44345
        samples = struct.unpack("<%dh" % w.getnframes(), w.readframes(w.getnframes()))
    assert samples[:16000] == (1,) * 16000
    assert samples[16000:32000] == (2,) * 16000
    assert samples[32000:] == (3,) * 12345
    assert out.stat().st_size == 44 + 2 * 44345
    assert not (tmp_path / "out.wav.part").exists()


def test_concat_accepts_paths_and_a_single_file(tmp_path):
    one = tmp_path / "one.wav"
    write_wav(one, [5, 6, 7])
    assert concat_wavs([one], tmp_path / "copy.wav") == 3
    assert (tmp_path / "copy.wav").read_bytes() == one.read_bytes()


def test_concat_of_the_real_test_audio_with_itself(tmp_path):
    src = AUDIO / "en_hello.wav"
    out = tmp_path / "double.wav"
    assert concat_wavs([src, src], out) == 2 * 55914
    with wave.open(str(out)) as w:
        assert w.getnframes() == 2 * 55914
        assert w.getframerate() == 16000


def test_concat_keeps_chunk_order_from_chunk_files(tmp_path):
    for index, value in ((999, 1), (1000, 2), (1001, 3)):
        write_wav(tmp_path / ("chunk_%d.wav" % index), [value] * 4)
    out = tmp_path / "seg.wav"
    concat_wavs(chunk_files(tmp_path), out)
    with wave.open(str(out)) as w:
        assert struct.unpack("<12h", w.readframes(12)) == (1,) * 4 + (2,) * 4 + (3,) * 4


def test_concat_walks_extra_header_chunks(tmp_path):
    info = b"LIST" + struct.pack("<I", 9) + b"INFOabcde" + b"\0"  # odd size, pad byte
    long_header = tmp_path / "long.wav"
    long_header.write_bytes(raw_wav(fmt_extra=info, data=struct.pack("<3h", 1, 2, 3)))
    plain = pcm_file(tmp_path / "plain.wav", [4, 5])
    out = tmp_path / "out.wav"
    assert concat_wavs([long_header, plain], out) == 5
    with wave.open(str(out)) as w:
        assert struct.unpack("<5h", w.readframes(5)) == (1, 2, 3, 4, 5)
    assert out.stat().st_size == 44 + 10


@pytest.mark.parametrize("declared", [0, 0xFFFFFFFF, 1000000], ids=["zero", "streaming", "too-large"])
def test_concat_tolerates_a_header_the_recorder_never_patched(tmp_path, declared):
    cut = tmp_path / "cut.wav"
    cut.write_bytes(raw_wav(data=struct.pack("<4h", 9, 8, 7, 6), declared=declared))
    out = tmp_path / "out.wav"
    assert concat_wavs([cut], out) == 4
    with wave.open(str(out)) as w:
        assert struct.unpack("<4h", w.readframes(4)) == (9, 8, 7, 6)


def test_concat_drops_a_half_written_trailing_sample(tmp_path):
    cut = tmp_path / "cut.wav"
    cut.write_bytes(raw_wav(data=struct.pack("<2h", 1, 2) + b"\x07", declared=5))
    assert concat_wavs([cut], tmp_path / "out.wav") == 2


def test_concat_rejects_unequal_formats_and_creates_nothing(tmp_path):
    a = pcm_file(tmp_path / "a.wav", [1] * 10, rate=16000)
    b = pcm_file(tmp_path / "b.wav", [1] * 10, rate=8000)
    out = tmp_path / "out.wav"
    with pytest.raises(ValueError, match="format differs"):
        concat_wavs([a, b], out)
    assert not out.exists() and not (tmp_path / "out.wav.part").exists()


def test_concat_rejects_stereo_next_to_mono(tmp_path):
    mono = pcm_file(tmp_path / "m.wav", [1] * 10)
    stereo = tmp_path / "s.wav"
    stereo.write_bytes(raw_wav(data=b"\0" * 8, channels=2))
    with pytest.raises(ValueError):
        concat_wavs([mono, stereo], tmp_path / "out.wav")


def test_concat_failure_keeps_an_existing_output(tmp_path):
    good = pcm_file(tmp_path / "g.wav", [1, 2, 3])
    out = tmp_path / "out.wav"
    concat_wavs([good], out)
    before = out.read_bytes()
    garbage = tmp_path / "garbage.wav"
    garbage.write_bytes(b"junk")
    with pytest.raises(ValueError):
        concat_wavs([good, garbage], out)
    assert out.read_bytes() == before
    assert not (tmp_path / "out.wav.part").exists()


def test_concat_missing_input_raises_oserror_and_creates_nothing(tmp_path):
    good = pcm_file(tmp_path / "g.wav", [1])
    with pytest.raises(OSError):
        concat_wavs([good, tmp_path / "missing.wav"], tmp_path / "out.wav")
    assert not (tmp_path / "out.wav").exists() and not (tmp_path / "out.wav.part").exists()


@pytest.mark.parametrize("blob,why", [
    (b"", "empty"),
    (b"RIFF\0\0\0\0WAVE", "no chunks"),
    (b"RIFX" + b"\0" * 40, "not riff"),
    (raw_wav(tag=3, data=b"\0" * 8, bits=32), "float"),
])
def test_read_wav_rejects_what_is_not_pcm_wav(tmp_path, blob, why):
    path = tmp_path / "bad.wav"
    path.write_bytes(blob)
    with pytest.raises(ValueError):
        read_wav(path)


def test_concat_with_no_input_raises(tmp_path):
    with pytest.raises(ValueError):
        concat_wavs([], tmp_path / "out.wav")
