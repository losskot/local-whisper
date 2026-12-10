"""LocalCliProvider and LocalServerProvider (SPEC 6.4, 6.5; PLAN T5).

whisper-cli does not exist on this machine, so the tests write a fake executable shell script
into a temporary directory. It records its argv (NUL separated) next to itself, prints what the
test asks for and can exit non-zero or hang. Nothing here touches the network except the
loopback mock server of the LocalServerProvider cases.
"""

import asyncio
import os
import stat
import time

import pytest

from localwhisper import paths
from localwhisper.netutil import ProviderError
from localwhisper.providers import (LOCAL_LAUNCH_NOTICE, Backend, LocalCliProvider, LocalServerProvider, Result,
                                    find_whisper_cli, make_local_provider)
from localwhisper.wavutil import write_wav
from tests.unit.mockhttp import MockServer, Reply, closed_port

STAMPED = ("[00:00:00.000 --> 00:00:03.000]   Hello  world.\n"
           "[00:00:03.000 --> 00:00:05.500]  Second   sentence here.\n")
AUTO_STDERR = ("whisper_init_from_file_with_params_no_state: loading model\n"
               "whisper_full_with_state: auto-detected language: ru (p = 0.974321)\n")


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def sh_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


def make_cli(directory, *, stdout="", stderr="", code=0, sleep=0, pidfile=None, name="whisper-cli"):
    """A fake whisper-cli. It writes its argv to `<script>.args` (NUL separated), then optionally
    records its pid and sleeps, then prints and exits with `code`."""
    path = directory / name
    lines = ["#!/bin/sh", 'printf \'%s\\0\' "$@" > "$0.args"']
    if pidfile:
        lines.append(f'echo $$ > {sh_quote(str(pidfile))}')
    if sleep:
        lines.append(f"sleep {sleep}")
    if stdout:
        lines.append(f"printf '%s' {sh_quote(stdout)}")
    if stderr:
        lines.append(f"printf '%s' {sh_quote(stderr)} >&2")
    lines.append(f"exit {code}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def process_group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    return True


def argv_of(cli):
    with open(f"{cli}.args", "rb") as f:
        return f.read().decode("utf-8").split("\0")[:-1]


@pytest.fixture
def wav(tmp_path):
    path = tmp_path / "seg_1.wav"
    write_wav(path, [100, -100] * 8000)
    return path


@pytest.fixture
def bindir(tmp_path):
    path = tmp_path / "bin"
    path.mkdir()
    return path


def provider(cli, model_path="/models/ggml-medium.bin", **kw):
    return LocalCliProvider(cli, model_path, **kw)


# ---------------------------------------------------------------- arguments

def test_arguments_for_a_fixed_language_without_a_prompt(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED)
    run(provider(cli).transcribe(wav, "en", ""))
    assert argv_of(cli) == ["-m", "/models/ggml-medium.bin", "-f", str(wav), "-l", "en", "--no-prints"]


def test_auto_language_drops_no_prints_and_a_prompt_is_appended(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED, stderr=AUTO_STDERR)
    run(provider(cli).transcribe(wav, "auto", "ru/uk/en sample"))
    assert argv_of(cli) == ["-m", "/models/ggml-medium.bin", "-f", str(wav), "-l", "auto", "--prompt", "ru/uk/en sample"]


def test_timestamps_are_not_disabled(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED)
    run(provider(cli).transcribe(wav, "uk", "x"))
    assert "-nt" not in argv_of(cli) and "--no-timestamps" not in argv_of(cli)


def test_the_prompt_is_one_argv_element_and_never_goes_through_a_shell(run, bindir, wav, tmp_path):
    marker = tmp_path / "pwned"
    prompt = f"$(touch {marker}); `touch {marker}` \"quoted\" 'single' -nt @file <x\nsecond line"
    cli = make_cli(bindir, stdout=STAMPED)
    run(provider(cli).transcribe(wav, "en", prompt))
    assert argv_of(cli)[-2:] == ["--prompt", prompt] and not marker.exists()


def test_a_null_language_means_auto(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED)
    run(provider(cli).transcribe(wav, None, ""))
    assert argv_of(cli)[4:6] == ["-l", "auto"] and "--no-prints" not in argv_of(cli)


# ---------------------------------------------------------------- output

def test_timestamp_markers_are_stripped_and_whitespace_collapsed(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED)
    assert run(provider(cli).transcribe(wav, "en", "")) == Result("Hello world. Second sentence here.", "en")


def test_the_upstream_fallback_sample_is_stripped_like_the_mac_does(run, bindir, wav):
    cli = make_cli(bindir, stdout="[00:00:00.000 --> 00:00:01.000] Вітаю world")
    assert run(provider(cli).transcribe(wav, "uk", "")) == Result("Вітаю world", "uk")


def test_auto_parses_the_detected_language_from_stderr(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED, stderr=AUTO_STDERR)
    result = run(provider(cli).transcribe(wav, "auto", ""))
    assert result.lang == "ru" and result.text.startswith("Hello world.")
    assert "auto-detected: ru" in log_text()


def test_auto_without_a_detection_line_gives_no_language(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED, stderr="nothing useful\n")
    assert run(provider(cli).transcribe(wav, "auto", "")).lang is None


def test_a_fixed_language_ignores_what_stderr_says(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED, stderr=AUTO_STDERR)
    assert run(provider(cli).transcribe(wav, "uk", "")).lang == "uk"


def test_empty_output_is_an_empty_result_not_an_error(run, bindir, wav):
    cli = make_cli(bindir, stdout="")
    assert run(provider(cli).transcribe(wav, "en", "")) == Result("", "en")


def test_non_utf8_output_is_replaced_not_fatal(run, bindir, wav):
    path = bindir / "whisper-cli"
    path.write_bytes(b"#!/bin/sh\nprintf 'ok \\377\\376 end'\n")
    path.chmod(0o755)
    assert run(provider(path).transcribe(wav, "en", "")).text.startswith("ok ")


def test_progress_lines_use_the_job_label(run, bindir, wav):
    cli = make_cli(bindir, stdout=STAMPED)
    run(provider(cli, model="medium").transcribe(wav, "en", "", label="pipeline: gen 71 seg 2"))
    text = log_text()
    assert "pipeline: gen 71 seg 2 starting whisper lang=en model=medium" in text
    assert f"pipeline: gen 71 seg 2 whisper(en) exit=0 outlen={len(STAMPED.encode())}" in text


def test_the_model_label_defaults_to_the_name_in_the_file_name():
    assert LocalCliProvider("/x", "/models/ggml-large-v3-turbo.bin").model == "large-v3-turbo"


# ---------------------------------------------------------------- failures

def test_a_non_zero_exit_raises_with_the_stderr_tail_and_logs_whisper_failed(run, bindir, wav):
    cli = make_cli(bindir, stderr="failed to load model\n", code=3)
    with pytest.raises(ProviderError) as info:
        run(provider(cli).transcribe(wav, "en", "", label="pipeline: gen 1 seg 1"))
    assert info.value.kind == "exit" and "status 3" in info.value.message and "failed to load model" in info.value.message
    assert "pipeline: gen 1 seg 1 whisper FAILED: failed to load model" in log_text()


@pytest.mark.parametrize("how", ["missing", "not_executable", "bad_format"])
def test_a_launch_failure_raises_and_posts_the_notification(run, bindir, wav, how):
    path = bindir / "whisper-cli"
    if how == "not_executable":
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o644)
    elif how == "bad_format":
        path.write_bytes(b"\x00\x01 not a program")
        path.chmod(0o755)
    notices = []
    with pytest.raises(ProviderError) as info:
        run(provider(path, notify=notices.append).transcribe(wav, "en", "", label="pipeline: gen 1 seg 1"))
    assert info.value.kind == "launch" and str(path) in info.value.message
    assert notices == [LOCAL_LAUNCH_NOTICE]
    assert f"pipeline: gen 1 seg 1 whisper FAILED to start: {path}" in log_text()


def test_the_notification_text_is_the_one_of_the_spec():
    assert LOCAL_LAUNCH_NOTICE == ("Local transcription could not start. "
                                   "Check the whisper-cli installation; audio is saved.")


def test_a_broken_notifier_does_not_hide_the_launch_error(run, bindir, wav):
    def broken(_text):
        raise RuntimeError("no bus")
    with pytest.raises(ProviderError) as info:
        run(provider(bindir / "missing", notify=broken).transcribe(wav, "en", ""))
    assert info.value.kind == "launch" and "notification failed" in log_text()


def test_a_stalled_whisper_cli_is_killed_with_its_children_and_times_out(run, bindir, wav, tmp_path):
    pidfile = tmp_path / "pid"
    cli = make_cli(bindir, sleep=30, pidfile=pidfile)
    notices = []
    started = time.monotonic()
    with pytest.raises(ProviderError) as info:
        run(provider(cli, notify=notices.append, timeout=0.4).transcribe(wav, "en", "", label="pipeline: gen 1 seg 1"))
    assert time.monotonic() - started < 5
    assert info.value.kind == "timeout" and notices == []              # a stall is not a launch failure
    assert "pipeline: gen 1 seg 1 whisper FAILED: no result after" in log_text()
    shell_pid = int(pidfile.read_text())
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(shell_pid, 0)
    assert not process_group_alive(shell_pid)              # `sleep 30` went with the shell


def test_the_caller_can_shorten_the_timeout_per_call(run, bindir, wav):
    cli = make_cli(bindir, sleep=30)
    started = time.monotonic()
    with pytest.raises(ProviderError) as info:
        run(provider(cli, timeout=100).transcribe(wav, "en", "", timeout=0.3))
    assert info.value.kind == "timeout" and time.monotonic() - started < 5


def test_cancelling_the_segment_kills_whisper_cli(run, bindir, wav, tmp_path):
    pidfile = tmp_path / "pid"
    cli = make_cli(bindir, sleep=30, pidfile=pidfile)

    async def scenario():
        task = asyncio.ensure_future(provider(cli).transcribe(wav, "en", ""))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if pidfile.exists() and pidfile.read_text().strip():
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(scenario())
    time.sleep(0.2)
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not process_group_alive(pid)


# ---------------------------------------------------------------- finding whisper-cli and the local provider

def test_find_whisper_cli_prefers_the_configured_path_even_when_it_is_missing(lw_dirs):
    assert find_whisper_cli("/nonexistent/whisper-cli") == "/nonexistent/whisper-cli"
    assert find_whisper_cli("~/x/whisper-cli") == str(lw_dirs.user_home / "x" / "whisper-cli")


def test_find_whisper_cli_uses_the_default_location_then_path(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert find_whisper_cli() is None
    path_dir = tmp_path / "bin_on_path"
    path_dir.mkdir()
    on_path = make_cli(path_dir)
    monkeypatch.setenv("PATH", str(path_dir))
    assert find_whisper_cli() == str(on_path)
    default_dir = lw_dirs.user_home / "whisper.cpp" / "build" / "bin"
    default_dir.mkdir(parents=True)
    default = make_cli(default_dir)
    assert find_whisper_cli() == str(default)            # the default location wins over PATH


def test_a_non_executable_file_at_the_default_location_is_ignored(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    default_dir = lw_dirs.user_home / "whisper.cpp" / "build" / "bin"
    default_dir.mkdir(parents=True)
    (default_dir / "whisper-cli").write_text("x")
    assert find_whisper_cli() is None


def test_make_local_provider_uses_whisper_cli_when_one_is_found(lw_dirs, monkeypatch, tmp_path):
    cli_dir = lw_dirs.user_home / "whisper.cpp" / "build" / "bin"
    cli_dir.mkdir(parents=True)
    cli = make_cli(cli_dir)
    (lw_dirs.home / "api.json").write_text('{"local":{"models_dir":"%s"}}' % (tmp_path / "models"))
    got = make_local_provider("medium", notify=print)
    assert isinstance(got, LocalCliProvider) and got.binary == str(cli) and got.notify is print
    assert got.model_path == str(tmp_path / "models" / "ggml-medium.bin") and got.model == "medium"


def test_make_local_provider_defaults_to_the_models_directory_of_the_settings(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    models = lw_dirs.user_home / "models" / "whisper"
    models.mkdir(parents=True)
    cli_dir = lw_dirs.user_home / "whisper.cpp" / "build" / "bin"
    cli_dir.mkdir(parents=True)
    make_cli(cli_dir)
    assert make_local_provider("small").model_path == str(models / "ggml-small.bin")


def test_make_local_provider_falls_back_to_the_local_server_without_whisper_cli(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    got = make_local_provider("large-v3-turbo")
    assert isinstance(got, LocalServerProvider) and got.url == "http://127.0.0.1:8003/inference"
    assert got.health_url == "http://127.0.0.1:8003/health" and got.name == "local" and got.model == "large-v3-turbo"


def test_make_local_provider_honours_server_url_and_retry(lw_dirs, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    (lw_dirs.home / "api.json").write_text('{"local":{"server_url":"http://127.0.0.1:9/inference"}}')
    got = make_local_provider("medium", retry={"base": 0.01})
    assert got.url == "http://127.0.0.1:9/inference" and got.retry == {"base": 0.01}


def test_an_invalid_model_name_is_replaced_by_the_default_fallback(lw_dirs, monkeypatch, tmp_path):
    cli = make_cli(tmp_path)
    (lw_dirs.home / "api.json").write_text('{"local":{"whisper_cli":"%s","models_dir":"/m"}}' % cli)
    got = make_local_provider("../../etc/passwd")
    assert got.model_path == "/m/ggml-large-v3-turbo.bin" and "invalid model name" in log_text()


# ---------------------------------------------------------------- LocalServerProvider

def test_the_local_server_gets_the_whisper_cpp_request_and_joins_segments(run, wav):
    reply = {"text": "ignored", "language": "russian", "segments": [{"text": " Привет"}, {"text": " мир."}]}
    with MockServer(default=Reply(200, json_body=reply)) as srv:
        got = LocalServerProvider(srv.url(), retry={"base": 0.01}, model="medium")
        result = run(got.transcribe(wav, "auto", "sample"))
    assert result == Result(" Привет мир.", "ru")
    fields = srv.requests[0].fields()
    assert fields == {"response_format": "verbose_json", "language": "auto", "temperature": "0", "prompt": "sample"}
    assert "model" not in fields                                            # the server has no model field


def test_the_local_server_probe_and_failure(run, wav):
    with MockServer() as srv:
        assert run(LocalServerProvider(srv.url()).probe()) is True
    dead = LocalServerProvider(f"http://127.0.0.1:{closed_port()}/inference", retry={"base": 0.01, "cap": 0.02})
    with pytest.raises(ProviderError) as info:
        run(dead.transcribe(wav, "en", ""))
    assert info.value.message == "connection refused"


# ---------------------------------------------------------------- through the chain

def api_json(lw_dirs, cli, models):
    (lw_dirs.home / "api.json").write_text('{"local":{"whisper_cli":"%s","models_dir":"%s"}}' % (cli, models))


def test_a_local_model_runs_whisper_cli_with_the_pinned_model(run, lw_dirs, bindir, wav, tmp_path):
    cli = make_cli(bindir, stdout=STAMPED)
    api_json(lw_dirs, cli, tmp_path / "models")
    backend = Backend.for_job("medium", gen=5)
    result = run(backend.transcribe(wav, "uk", "p", seg=1))
    assert result == Result("Hello world. Second sentence here.", "uk")
    assert argv_of(cli)[:2] == ["-m", str(tmp_path / "models" / "ggml-medium.bin")]
    assert "pipeline: gen 5 seg 1 starting whisper lang=uk model=medium" in log_text()


def test_the_api_mode_fallback_runs_the_fallback_model_not_the_api_sentinel(run, lw_dirs, bindir, wav, tmp_path):
    cli = make_cli(bindir, stdout=STAMPED)
    api_json(lw_dirs, cli, tmp_path / "models")
    dead = closed_port()
    (lw_dirs.home / "api.json").write_text(
        '{"providers":[{"kind":"whispercpp","url":"http://127.0.0.1:%d/inference"}],'
        '"local":{"whisper_cli":"%s","models_dir":"%s"}}' % (dead, cli, tmp_path / "models"))

    async def scenario():
        backend = Backend.for_job("API", gen=6, azure=None, retry={"base": 0.01, "cap": 0.02})
        backend.start_probe()
        return backend, await backend.transcribe(wav, "en", "", seg=1)
    backend, result = run(scenario())
    assert backend.name == "local" and result.text == "Hello world. Second sentence here."
    assert argv_of(cli)[:2] == ["-m", str(tmp_path / "models" / "ggml-large-v3-turbo.bin")]
    assert "pipeline: gen 6 selected local" in log_text()


def test_launch_failure_completes_the_segment_empty_and_raises_the_notification_callback(run, lw_dirs, bindir, wav, tmp_path):
    api_json(lw_dirs, bindir / "missing-cli", tmp_path / "models")
    notices = []
    backend = Backend.for_job("medium", gen=7, notify=notices.append)
    results = [run(backend.transcribe(wav, "en", "", seg=n)) for n in (1, 2)]
    assert results == [Result("", None), Result("", None)]
    assert notices == [LOCAL_LAUNCH_NOTICE, LOCAL_LAUNCH_NOTICE]               # once per segment, like the Mac
    assert "pipeline: gen 7 seg 1 local failed: could not start" in log_text()


def test_a_non_zero_exit_completes_the_segment_empty_through_the_chain(run, lw_dirs, bindir, wav, tmp_path):
    cli = make_cli(bindir, stderr="failed to load model", code=1)
    api_json(lw_dirs, cli, tmp_path / "models")
    assert run(Backend.for_job("medium").transcribe(wav, "en", "", seg=1)) == Result("", None)


def test_a_stalled_whisper_cli_completes_the_segment_empty_through_the_chain(run, lw_dirs, bindir, wav, tmp_path):
    cli = make_cli(bindir, sleep=30)
    api_json(lw_dirs, cli, tmp_path / "models")
    started = time.monotonic()
    result = run(Backend.for_job("medium").transcribe(wav, "en", "", seg=1, timeout=0.3))
    assert result == Result("", None) and time.monotonic() - started < 5
    assert "no result after" in log_text()
