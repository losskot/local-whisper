"""WAV helpers for the recording pipeline (SPEC 5.1, 5.2).

  chunk_files(dir)        recorder chunks of one dictation in numeric order (M:417-436)
  wav_rms(path)           RMS of a 16-bit mono WAV, header skipped as 44 bytes (M:440-457)
  split_at_silence(...)   groups of at most `max_secs` chunks, cut at the quietest
                          chunk of the last `lookback` ones (M:463-496)
  concat_wavs(paths, out) join equal-format PCM WAVs without a subprocess
  write_wav(path, samples, rate=16000)

All functions are pure standard library. The recorder contract (SPEC 4.3) gives every
chunk a 44-byte header; `wav_rms` relies on that, while `read_wav` and `concat_wavs`
walk the RIFF chunks and so also accept a longer header.
"""

import array
import math
import os
import re
import struct
import sys

from . import log as _logmod

HEADER_BYTES = 44
SAMPLE_RATE = 16000

_CHUNK_NAME = re.compile(r"chunk_.*\.wav", re.DOTALL)
_CHUNK_INDEX = re.compile(r"chunk_([0-9]+)\.wav$")

_PCM = 1
_STREAMING_SIZE = 0xFFFFFFFF


# ------------------------------------------------------------------ chunk listing

def chunk_files(directory):
    """Paths of `chunk_*.wav` in `directory`, sorted by the integer after `chunk_`.

    The recorder numbers with `%03d`, so `chunk_1000.wav` follows `chunk_999.wav`; a string
    sort would put it before `chunk_999.wav` and splice the tail of a recording longer than
    16 min 40 s into the middle. Ties go by path. `chunk_000.wav.part` (a chunk still being
    written) does not match. A missing or unreadable directory gives an empty list.
    """
    directory = os.fspath(directory)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    paths = []
    for name in names:
        if _CHUNK_NAME.fullmatch(name):
            paths.append(os.path.join(directory, name))

    def key(path):
        found = _CHUNK_INDEX.search(os.path.basename(path))
        return (int(found.group(1)) if found else 0, path)

    paths.sort(key=key)
    return paths


# ------------------------------------------------------------------ RMS

def _sum_of_squares(samples):
    sumprod = getattr(math, "sumprod", None)
    if sumprod is not None:
        return sumprod(samples, samples)
    return sum(s * s for s in samples)


def wav_rms(path):
    """RMS of the little-endian signed 16-bit samples after the first 44 bytes.

    Returns +infinity for a missing or unreadable file or fewer than 2 data bytes, so a
    chunk that cannot be measured is never picked as the quiet place to cut. A trailing
    odd byte is ignored.
    """
    try:
        with open(path, "rb") as f:
            f.seek(HEADER_BYTES)
            data = f.read()
    except OSError:
        return math.inf
    count = len(data) // 2
    if count < 1:
        return math.inf
    samples = array.array("h")
    samples.frombytes(data[:count * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return math.sqrt(float(_sum_of_squares(samples)) / count)


# ------------------------------------------------------------------ silence-aware split

def _floor_text(value):
    """`math.floor(x)` as Lua 5.3 prints it in a string: an integer, or inf."""
    if math.isinf(value):
        return "inf" if value > 0 else "-inf"
    floored = math.floor(value)
    if abs(floored) < 2 ** 63:
        return str(floored)
    return "%.14g" % floored  # a float that no integer holds, as Lua prints it


def split_at_silence(chunks, max_secs=55, lookback=8, rms=wav_rms, log=None):
    """Split `chunks` (a list of paths, one per second) into groups of at most `max_secs`.

    A cut lands on the quietest chunk among the last `lookback` ones of the window, never
    earlier than halfway through it; the scan runs from the hard end backwards, the first
    minimum wins ties, and it stops at once on a chunk under RMS 300. Each cut logs
    `split: seg ends at chunk J (RMS=R, hard=H)` (J and H count from 1 within `chunks`).
    The trailing group is not logged. `rms(chunk)` and `log(message)` are injectable.
    """
    max_secs = int(max_secs)
    if max_secs < 1:
        raise ValueError("max_secs must be at least 1")
    if log is None:
        log = _logmod.log
    total = len(chunks)
    groups = []
    start = 1
    while start <= total:
        if total - start + 1 <= max_secs:
            groups.append(list(chunks[start - 1:]))
            break
        hard_end = start + max_secs - 1
        scan_start = max(start + max_secs // 2, hard_end - lookback + 1)
        best_idx, best_rms = hard_end, math.inf
        for j in range(hard_end, scan_start - 1, -1):
            value = rms(chunks[j - 1])
            if value < best_rms:
                best_rms, best_idx = value, j
                if value < 300:
                    break  # near-silence found, good enough
        groups.append(list(chunks[start - 1:best_idx]))
        log("split: seg ends at chunk %d (RMS=%s, hard=%d)" % (best_idx, _floor_text(best_rms), hard_end))
        start = best_idx + 1
    return groups


# ------------------------------------------------------------------ reading and writing WAV

class WavData:
    """The parts of a PCM WAV that concatenation needs."""

    __slots__ = ("fmt", "pcm")

    def __init__(self, fmt, pcm):
        self.fmt = fmt    # the first 16 bytes of the `fmt ` chunk
        self.pcm = pcm    # sample bytes, a whole number of frames

    @property
    def channels(self):
        return struct.unpack_from("<H", self.fmt, 2)[0]

    @property
    def rate(self):
        return struct.unpack_from("<I", self.fmt, 4)[0]

    @property
    def bits(self):
        return struct.unpack_from("<H", self.fmt, 14)[0]

    @property
    def frame_bytes(self):
        return struct.unpack_from("<H", self.fmt, 12)[0]

    @property
    def frames(self):
        return len(self.pcm) // self.frame_bytes


def read_wav(path):
    """Parse a PCM WAV by walking its RIFF chunks; raise ValueError when it is not one.

    The data length is the declared one, cut to the bytes present. A recorder killed before
    it could patch the header leaves 0 or 0xFFFFFFFF there; the bytes after the header are
    then taken as the data.
    """
    with open(path, "rb") as f:
        blob = f.read()
    if len(blob) < 12 or blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise ValueError("%s: not a RIFF/WAVE file" % path)
    fmt = None
    pos = 12
    while pos + 8 <= len(blob):
        tag = blob[pos:pos + 4]
        size = struct.unpack_from("<I", blob, pos + 4)[0]
        body = pos + 8
        if tag == b"fmt ":
            if size < 16 or body + 16 > len(blob):
                raise ValueError("%s: truncated fmt chunk" % path)
            fmt = blob[body:body + 16]
        elif tag == b"data":
            if fmt is None:
                raise ValueError("%s: data chunk before fmt chunk" % path)
            remaining = len(blob) - body
            if size > remaining or size == _STREAMING_SIZE or (size == 0 and remaining > 0):
                size = remaining
            tag_id, channels, _rate, _byte_rate, align, bits = struct.unpack("<HHIIHH", fmt)
            if tag_id != _PCM:
                raise ValueError("%s: not PCM (format tag %d)" % (path, tag_id))
            if channels < 1 or align < 1 or bits < 1:
                raise ValueError("%s: invalid fmt chunk" % path)
            size -= size % align
            return WavData(fmt, blob[body:body + size])
        pos = body + size + (size & 1)
    raise ValueError("%s: no data chunk" % path)


def _identity(fmt):
    """Format tag, channels, rate and bits: what must match for samples to be joined."""
    return fmt[:8] + fmt[14:16]


def _header(fmt, data_bytes):
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE"
            + b"fmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", data_bytes))


def _publish(path, write_body):
    """Write to `<path>.part`, then rename, so a reader never sees a half-written file."""
    path = os.fspath(path)
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as out:
            write_body(out)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def concat_wavs(paths, out):
    """Join PCM WAVs of one format into `out` (a canonical 44-byte header) and return the
    number of frames written.

    Raises ValueError for an empty list, a file that is not PCM WAV, or a format that
    differs from the first file's; `out` is not created or changed in that case. The
    inputs are read one at a time, so a long dictation does not sit in memory twice.
    """
    paths = [os.fspath(p) for p in paths]
    if not paths:
        raise ValueError("concat_wavs: no input files")
    state = {"frames": 0}

    def write_body(dest):
        first_fmt = None
        data_bytes = 0
        dest.write(b"\0" * HEADER_BYTES)
        for path in paths:
            wav = read_wav(path)
            if first_fmt is None:
                first_fmt = wav.fmt
            elif _identity(wav.fmt) != _identity(first_fmt):
                raise ValueError("%s: format differs from %s" % (path, paths[0]))
            dest.write(wav.pcm)
            data_bytes += len(wav.pcm)
        if data_bytes > 0xFFFFFFFF - 36:
            raise ValueError("concat_wavs: result exceeds the 4 GiB WAV limit")
        dest.seek(0)
        dest.write(_header(first_fmt, data_bytes))
        state["frames"] = data_bytes // struct.unpack_from("<H", first_fmt, 12)[0]

    _publish(out, write_body)
    return state["frames"]


def write_wav(path, samples, rate=SAMPLE_RATE):
    """Write mono 16-bit PCM and return the number of samples.

    `samples` is raw little-endian int16 bytes, an `array('h')`, or an iterable of numbers;
    numbers are rounded and clipped to the int16 range.
    """
    if isinstance(samples, (bytes, bytearray, memoryview)):
        raw = bytes(samples)
        if len(raw) % 2:
            raise ValueError("write_wav: odd number of bytes for 16-bit samples")
    else:
        values = array.array("h", (max(-32768, min(32767, int(round(s)))) for s in samples))
        if sys.byteorder == "big":
            values.byteswap()
        raw = values.tobytes()
    fmt = struct.pack("<HHIIHH", _PCM, 1, rate, rate * 2, 2, 16)
    header = _header(fmt, len(raw))

    def write_body(dest):
        dest.write(header)
        dest.write(raw)

    _publish(path, write_body)
    return len(raw) // 2
