"""`python -m localwhisper.cli feed` and `last-insert` against a mock whisper server on
loopback (no real server, no audio hardware, nothing typed): the real pipeline, the real
recorder process on a `file:` source, the overlay model and the in-memory inserter.
"""

import json
import wave
from pathlib import Path

import pytest

from localwhisper import cli, paths
from tests.unit.mockhttp import MockServer, Reply, closed_port

AUDIO = Path(__file__).resolve().parents[1] / "audio"
FAST_FEED = ["--speed", "100"]


def says(text, language="english"):
    return Reply(200, json_body={"text": text, "language": language})


def spec(server):
    return f"whispercpp:{server.url()}"


def feed(capsys, *argv):
    code = cli.main(["feed", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def json_line(out):
    lines = out.strip().splitlines()
    assert len(lines) == 1, out
    return json.loads(lines[0])


@pytest.fixture(autouse=True)
def no_whisper_cli(monkeypatch, tmp_path):
    """The local fallback must be the server of api.json even on a machine with whisper-cli."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def test_feed_dictates_a_wav_through_the_whole_pipeline_into_the_memory_sink(capsys):
    with MockServer(default=says(" Hello world, this is a test.")) as srv:
        code, out, err = feed(capsys, str(AUDIO / "en_hello.wav"), "--lang", "en", "--provider", spec(srv), *FAST_FEED)
        posts = [r for r in srv.requests if r.method == "POST"]
        gets = [r for r in srv.requests if r.method == "GET"]
    assert code == 0 and err == ""
    result = json_line(out)
    assert result["text"] == "Hello world, this is a test." and result["inserted"] is True
    assert result["segments"] == 1 and result["target_ok"] is True and result["lang"] == "en" and result["mode"] == "paste"
    assert list(result)[:4] == ["text", "inserted", "segments", "target_ok"]
    assert result["overlay"] == ["Listening...", "...", "... 1/10", "", "Transcribing...", "Transcribing... (1 left)",
                                 "Hello world, this is a test. [EN]"]
    assert result["sounds"] == ["Tink", "Pop", "Tink", "Glass"] and result["notifications"] == []
    assert len(posts) == 1 and posts[0].fields()["language"] == "en" and gets == []        # the override is not probed
    with wave.open(str(AUDIO / "en_hello.wav")) as src:
        frames = src.getnframes()
    assert len(posts[0].file()[1]) == 44 + 2 * frames                                       # the four chunks, rejoined


def test_the_run_leaves_a_health_line_an_archive_directory_and_the_recent_entry(capsys):
    with MockServer(default=says(" One.")) as srv:
        code, out, _err = feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", spec(srv), *FAST_FEED)
    assert code == 0
    log = paths.log_file().read_text(encoding="utf-8")
    assert log.count("recording: captured") == 1 and "pipeline: gen 1 selected lan" in log
    archive = sorted(paths.archive_dir().iterdir())
    assert len(archive) == 1 and archive[0].name.endswith("_g1") and (archive[0] / "chunk_000.wav").exists()
    entries = json.loads((paths.lw_home() / "recent.json").read_text(encoding="utf-8"))
    assert [e["text"] for e in entries] == ["One."] and entries[0]["inserted"] is True


def test_last_insert_prints_what_the_last_feed_inserted_and_fails_when_nothing_was(capsys):
    assert cli.main(["last-insert"]) == 1 and "nothing was inserted" in capsys.readouterr().err
    with MockServer(default=says(" First words.")) as srv:
        feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", spec(srv), *FAST_FEED)
        assert cli.main(["last-insert"]) == 0 and capsys.readouterr().out == "First words.\n"
        srv.default = says("")
        code, out, _err = feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", spec(srv), *FAST_FEED)
    assert code == 0 and json_line(out)["inserted"] is False
    assert cli.main(["last-insert"]) == 1


def test_an_empty_dictation_prints_empty_text_exits_zero_and_require_text_makes_it_exit_one(capsys):
    with MockServer(default=says("")) as srv:
        code, out, _ = feed(capsys, str(AUDIO / "silence_5s.wav"), "--provider", spec(srv), *FAST_FEED)
        assert code == 0
        result = json_line(out)
        assert result["text"] == "" and result["inserted"] is False and result["segments"] == 1
        assert result["lang"] is None and result["sounds"] == ["Tink", "Pop", "Tink"]       # no chime
        code, out, _ = feed(capsys, str(AUDIO / "silence_5s.wav"), "--provider", spec(srv), "--require-text", *FAST_FEED)
    assert code == 1 and json_line(out)["inserted"] is False
    assert not (paths.lw_home() / "recent.json").exists()                                   # nothing to remember


def test_a_refused_first_provider_falls_to_the_local_server_of_api_json(capsys):
    with MockServer(default=says(" From the local server.")) as local:
        (paths.lw_home() / "api.json").write_text(json.dumps({"local": {"server_url": local.url()}}))
        dead = f"http://127.0.0.1:{closed_port()}/inference"
        code, out, _err = feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", f"whispercpp:{dead}", *FAST_FEED)
        assert [r.method for r in local.requests] == ["POST"]
    assert code == 0 and json_line(out)["text"] == "From the local server."
    assert "seg 1 lan failed: connection refused - using local" in paths.log_file().read_text(encoding="utf-8")


def test_without_a_provider_option_the_chain_comes_from_the_settings_directory(capsys):
    with MockServer(default=says(" Local mode.")) as local:
        (paths.lw_home() / "api.json").write_text(json.dumps({"local": {"server_url": local.url()}}))
        code, out, _err = feed(capsys, str(AUDIO / "en_hello.wav"), *FAST_FEED)
        assert len(local.requests) == 1
    assert code == 0 and json_line(out)["text"] == "Local mode."
    assert "selected" not in paths.log_file().read_text(encoding="utf-8")                  # local mode has one stage


def test_the_language_option_is_the_dictation_language(capsys):
    with MockServer(default=says(" Привіт.", "ukrainian")) as srv:
        code, out, _ = feed(capsys, str(AUDIO / "uk_hello.wav"), "--lang", "uk", "--provider", spec(srv), *FAST_FEED)
        assert srv.requests[-1].fields()["language"] == "uk"
    assert code == 0 and json_line(out)["overlay"][-1] == "Привіт. [UK]"
    assert (paths.lw_home() / "lang").read_text(encoding="utf-8") == "uk"


@pytest.mark.parametrize("missing", ["LW_HOME", "LW_STATE_DIR", "LW_RUNTIME_DIR"])
def test_feed_refuses_to_run_unless_all_three_directories_are_redirected(capsys, monkeypatch, missing):
    monkeypatch.delenv(missing)
    code, out, err = feed(capsys, str(AUDIO / "en_hello.wav"))
    assert code == 2 and out == "" and missing in err and "refusing to run" in err


def test_a_bad_provider_spec_and_a_missing_file_are_usage_errors(capsys):
    code, out, err = feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", "azure:https://example.invalid")
    assert code == 2 and out == "" and "unsupported provider spec" in err
    code, out, _err = feed(capsys, str(AUDIO / "nope.wav"))
    assert code == 1 and "no such file" in json_line(out)["error"]


def test_the_harness_never_plays_a_sound_or_touches_a_clipboard(capsys, monkeypatch):
    import subprocess
    started = []
    real = subprocess.Popen.__init__

    def spy(self, args, *a, **kw):
        started.append(list(args) if not isinstance(args, str) else [args])
        return real(self, args, *a, **kw)
    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    with MockServer(default=says(" Quiet.")) as srv:
        code, _out, _err = feed(capsys, str(AUDIO / "en_hello.wav"), "--provider", spec(srv), *FAST_FEED)
    assert code == 0
    forbidden = {"pw-play", "paplay", "aplay", "wl-copy", "wl-paste", "xclip", "xsel", "ydotool", "xdotool", "wtype"}
    assert not [a for a in started if Path(a[0]).name in forbidden]
