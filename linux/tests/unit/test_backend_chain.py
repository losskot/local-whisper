"""The per-job backend chain (SPEC 6.1, PLAN T5). The case names mirror the upstream
`fallback:` and `progress:` checks of tests/test_init.lua section 8g.

Providers are scripted fakes whose calls can be held and settled by the test, so the order of
concurrent failures is deterministic. Nothing here touches the network except the tests that
build a chain with `Backend.for_job`, which only construct providers.
"""

import asyncio

import pytest

from localwhisper import config, paths
from localwhisper.config import AzureConfig
from localwhisper.netutil import ProviderError
from localwhisper.providers import (AzureProvider, Backend, LocalCliProvider, LocalServerProvider, OpenAIProvider,
                                    Provider, Result, WhisperCppProvider, build_chain)

HOLD = object()


class Fake(Provider):
    """Scripted provider. `script` holds, per call, a Result, an exception to raise, or HOLD
    (the call waits until the test settles it with `settle`)."""

    def __init__(self, name, *, healthy=True, hold_probe=False, remote=True):
        self.name = name
        self.remote = remote
        self.script = []
        self.calls = []
        self.held = []
        self.healthy = healthy
        self.hold_probe = hold_probe
        self.probes = 0
        self.probe_future = None

    async def probe(self, timeout=2.0):
        self.probes += 1
        if self.hold_probe:
            self.probe_future = asyncio.get_running_loop().create_future()
            return await self.probe_future
        return self.healthy

    async def transcribe(self, wav, lang, prompt, timeout=60, label=None):
        self.calls.append({"wav": wav, "lang": lang, "prompt": prompt, "timeout": timeout, "label": label})
        reply = self.script.pop(0) if self.script else Result(f"text from {self.name}", "en")
        if reply is HOLD:
            future = asyncio.get_running_loop().create_future()
            self.held.append(future)
            reply = await future
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def settle(self, reply, index=0):
        self.held.pop(index).set_result(reply)


async def settle(times=6):
    for _ in range(times):
        await asyncio.sleep(0)


def log_text():
    try:
        return paths.log_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def chain(*stages, gen=71, **kw):
    return Backend(list(stages), gen=gen, **kw)


def lan_azure_local(**kw):
    return Fake("lan", **kw), Fake("azure"), Fake("local", remote=False)


def start(backend, seg=1, lang="uk", prompt="mixed-language sample", **kw):
    return asyncio.ensure_future(backend.transcribe("/seg.wav", lang, prompt, seg=seg, **kw))


# ---------------------------------------------------------------- selection and the probe

def test_lan_is_tried_first_with_the_snapshotted_language_and_prompt(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        backend = chain(lan, azure, local)
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "uk", "mixed-language sample", seg=1)
        assert result == Result("text from lan", "uk")
        assert [c["lang"] for c in lan.calls] == ["uk"] and lan.calls[0]["prompt"] == "mixed-language sample"
        assert azure.calls == [] and local.calls == []
        assert backend.name == "lan"
    run(scenario())


def test_a_segment_waits_for_the_probe_instead_of_choosing_lan_optimistically(run):
    async def scenario():
        lan, azure, local = lan_azure_local(hold_probe=True)
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend)
        await settle()
        assert lan.calls == [] and azure.calls == [] and local.calls == []
        assert backend.waiting == 1 and backend.name is None and not task.done()
        lan.probe_future.set_result(True)
        assert (await task).text == "text from lan"
        assert backend.waiting == 0 and backend.name == "lan"
    run(scenario())


def test_an_unhealthy_probe_selects_azure_and_releases_waiting_audio(run):
    async def scenario():
        lan, azure, local = lan_azure_local(hold_probe=True)
        backend = chain(lan, azure, local)
        backend.start_probe()
        first, second = start(backend, 1), start(backend, 2)
        await settle()
        assert backend.waiting == 2
        lan.probe_future.set_result(False)
        await asyncio.gather(first, second)
        assert backend.name == "azure" and lan.calls == [] and len(azure.calls) == 2 and local.calls == []
        assert "pipeline: gen 71 selected azure" in log_text()
    run(scenario())


def test_an_unhealthy_probe_selects_local_when_azure_is_not_configured(run):
    async def scenario():
        lan, local = Fake("lan", healthy=False), Fake("local", remote=False)
        backend = chain(lan, local)
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "en", "", seg=1)
        assert result.text == "text from local" and backend.name == "local" and lan.calls == []
    run(scenario())


def test_a_probe_that_raises_counts_as_unhealthy(run):
    async def scenario():
        class Broken(Fake):
            async def probe(self, timeout=2.0):
                raise RuntimeError("boom")
        lan, local = Broken("lan"), Fake("local", remote=False)
        backend = chain(lan, local)
        backend.start_probe()
        await backend.transcribe("/seg.wav", "en", "", seg=1)
        assert backend.name == "local"
    run(scenario())


def test_the_probe_runs_once_per_dictation_and_transcribe_starts_it_when_the_pipeline_did_not(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        backend = chain(lan, azure, local)
        await backend.transcribe("/seg.wav", "en", "", seg=1)         # no start_probe() call before
        backend.start_probe()
        backend.start_probe()
        await backend.transcribe("/seg.wav", "en", "", seg=2)
        assert lan.probes == 1 and backend.probe_count == 1
    run(scenario())


def test_a_local_model_is_pinned_from_the_start_without_probing(run):
    async def scenario():
        local = Fake("local", remote=False)
        backend = chain(local)
        assert backend.name == "local" and backend.waiting == 0
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "en", "", seg=1)
        assert result.text == "text from local" and local.probes == 0 and backend.probe_count == 0
    run(scenario())


def test_a_late_probe_result_never_overrides_a_stage_that_is_already_chosen(run):
    async def scenario():
        lan, azure, local = lan_azure_local(hold_probe=True)
        backend = chain(lan, azure, local)
        backend.start_probe()
        await settle()
        backend.index = 2                       # chosen by some other path while the probe is out
        lan.probe_future.set_result(True)
        await settle()
        assert backend.name == "local"
    run(scenario())


# ---------------------------------------------------------------- falling down

def test_lan_failure_retries_the_same_audio_through_azure(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ProviderError("connect", "connection refused")]
        backend = chain(lan, azure, local)
        backend.start_probe()
        result = await backend.transcribe("/seg_1.wav", "uk", "sample", seg=1)
        assert result.text == "text from azure" and backend.name == "azure"
        assert azure.calls[0]["wav"] == "/seg_1.wav" and azure.calls[0]["prompt"] == "sample" and azure.calls[0]["lang"] == "uk"
        assert "pipeline: gen 71 seg 1 lan failed: connection refused - using azure" in log_text()
    run(scenario())


def test_azure_failure_finally_starts_the_local_fallback(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ProviderError("timeout", "request timed out")]
        azure.script = [ProviderError("http", "server returned an error: HTTP 401", status=401)]
        backend = chain(lan, azure, local)
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "uk", "", seg=1)
        assert result.text == "text from local" and backend.name == "local"
        assert len(lan.calls) == len(azure.calls) == len(local.calls) == 1
        text = log_text()
        assert "seg 1 lan failed: request timed out - using azure" in text
        assert "seg 1 azure failed: server returned an error: HTTP 401 - using local" in text
    run(scenario())


def test_progress_provider_retries_never_count_the_same_audio_twice(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ProviderError("connect", "connection refused")]
        azure.script = [ProviderError("timeout", "request timed out")]
        submitted = []
        backend = chain(lan, azure, local)
        backend.start_probe()
        await backend.transcribe("/seg.wav", "en", "", seg=1, on_submit=lambda: submitted.append(1))
        assert submitted == [1] and len(lan.calls) + len(azure.calls) + len(local.calls) == 3
    run(scenario())


def test_progress_submission_happens_before_any_transcript_returns(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD]
        submitted = []
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend, on_submit=lambda: submitted.append(len(lan.calls)))
        await settle()
        assert submitted == [0] and len(lan.calls) == 1      # counted just before the request went out ...
        assert not task.done()                               # ... while no transcript has come back
        lan.settle(Result("done", "en"))
        await task
    run(scenario())


def test_progress_a_segment_that_waits_for_the_probe_is_counted_once_it_reaches_a_provider(run):
    async def scenario():
        lan, azure, local = lan_azure_local(hold_probe=True)
        submitted = []
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend, on_submit=lambda: submitted.append(1))
        await settle()
        assert submitted == []
        lan.probe_future.set_result(True)
        await task
        assert submitted == [1]
    run(scenario())


def test_a_failing_on_submit_callback_does_not_lose_the_segment(run):
    async def scenario():
        local = Fake("local", remote=False)
        def broken():
            raise RuntimeError("bar is gone")
        result = await chain(local).transcribe("/seg.wav", "en", "", seg=1, on_submit=broken)
        assert result.text == "text from local" and "on_submit failed" in log_text()
    run(scenario())


def test_a_late_lan_failure_cannot_upgrade_local_back_to_azure(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD, HOLD]
        azure.script = [HOLD]
        backend = chain(lan, azure, local)
        backend.start_probe()
        first, second = start(backend, 1), start(backend, 2)
        await settle()
        assert len(lan.held) == 2
        lan.settle(ProviderError("connect", "offline"), 0)            # first LAN call fails -> azure
        await settle()
        assert backend.name == "azure" and len(azure.held) == 1
        azure.settle(ProviderError("http", "server returned an error: HTTP 429", status=429))   # azure fails -> local
        await settle()
        assert backend.name == "local"
        lan.settle(ProviderError("timeout", "late LAN error"), 0)     # the second LAN call fails late
        r1, r2 = await asyncio.gather(first, second)
        assert backend.name == "local"
        assert len(azure.calls) == 1                                    # never asked again
        assert len(local.calls) == 2 and r1.text == r2.text == "text from local"
        assert "seg 2 lan failed: late LAN error - using local" in log_text()
    run(scenario())


def test_concurrent_failures_only_move_the_chain_down(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD, HOLD, HOLD]
        backend = chain(lan, azure, local)
        backend.start_probe()
        tasks = [start(backend, n) for n in (1, 2, 3)]
        await settle()
        for _ in range(3):
            lan.settle(ProviderError("timeout", "request timed out"))
        await asyncio.gather(*tasks)
        assert backend.name == "azure"                  # three failures of the same stage: one step, not three
        assert len(azure.calls) == 3 and local.calls == []
    run(scenario())


def test_later_segments_stay_local_without_probing_again(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ProviderError("connect", "refused")]
        azure.script = [ProviderError("connect", "refused")]
        backend = chain(lan, azure, local)
        backend.start_probe()
        await backend.transcribe("/seg.wav", "en", "", seg=1)
        probes, lan_calls, azure_calls = lan.probes, len(lan.calls), len(azure.calls)
        for n in (2, 3):
            backend.start_probe()
            result = await backend.transcribe("/seg.wav", "en", "", seg=n)
            assert result.text == "text from local"
        assert (lan.probes, len(lan.calls), len(azure.calls)) == (probes, lan_calls, azure_calls)
        assert len(local.calls) == 3
    run(scenario())


def test_local_failure_completes_the_segment_empty_instead_of_hanging(run):
    async def scenario():
        local = Fake("local", remote=False)
        local.script = [ProviderError("exit", "whisper-cli exited with status 1: failed to load model")]
        result = await chain(local).transcribe("/seg.wav", "en", "", seg=3)
        assert result == Result("", None)
        assert "seg 3 local failed: whisper-cli exited with status 1: failed to load model - segment left empty" in log_text()
    run(scenario())


def test_every_stage_failing_ends_with_an_empty_segment(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ProviderError("connect", "refused")]
        azure.script = [ProviderError("timeout", "request timed out")]
        local.script = [ProviderError("launch", "could not start")]
        backend = chain(lan, azure, local)
        backend.start_probe()
        assert await backend.transcribe("/seg.wav", "en", "", seg=1) == Result("", None)
    run(scenario())


def test_a_provider_bug_counts_as_a_failure_and_falls_down(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [ValueError("not a ProviderError")]
        backend = chain(lan, azure, local)
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "en", "", seg=1)
        assert result.text == "text from azure"
        assert "seg 1 lan failed: request error: not a ProviderError - using azure" in log_text()
    run(scenario())


# ---------------------------------------------------------------- abandoned jobs

def test_an_abandoned_job_never_starts_a_new_transcription(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        backend = chain(lan, azure, local)
        backend.abandon()
        assert await backend.transcribe("/seg.wav", "en", "", seg=1) is None
        backend.start_probe()
        assert lan.probes == 0 and lan.calls == [] and azure.calls == [] and local.calls == []
    run(scenario())


def test_emergency_stop_prevents_a_remote_error_from_launching_fallback(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD]
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend)
        await settle()
        backend.abandon()
        lan.settle(ProviderError("connect", "offline"))
        assert await task is None
        assert azure.calls == [] and local.calls == []
    run(scenario())


def test_a_remote_answer_that_arrives_after_the_stop_is_dropped(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD]
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend)
        await settle()
        backend.abandon()
        lan.settle(Result("too late", "en"))
        assert await task is None
    run(scenario())


def test_abandoning_releases_segments_that_wait_for_the_probe(run):
    async def scenario():
        lan, azure, local = lan_azure_local(hold_probe=True)
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend)
        await settle()
        assert backend.waiting == 1
        backend.abandon()
        assert await asyncio.wait_for(task, 1) is None
        assert backend.waiting == 0 and lan.calls == [] and backend.name is None
    run(scenario())


def test_cancelling_a_segment_leaves_the_chain_usable_for_the_next_one(run):
    async def scenario():
        lan, azure, local = lan_azure_local()
        lan.script = [HOLD]
        backend = chain(lan, azure, local)
        backend.start_probe()
        task = start(backend, 1)
        await settle()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await backend.transcribe("/seg.wav", "en", "", seg=2)).text == "text from lan"
    run(scenario())


# ---------------------------------------------------------------- results

def test_azure_success_preserves_mixed_language_text_and_the_detected_language(run):
    async def scenario():
        lan, azure, local = lan_azure_local(healthy=False)
        azure.script = [Result("  Привет   world \n", "ru")]
        backend = chain(lan, azure, local)
        backend.start_probe()
        result = await backend.transcribe("/seg.wav", "auto", "", seg=1)
        assert result == Result("Привет world", "ru") and backend.name == "azure"
    run(scenario())


@pytest.mark.parametrize("requested,detected,expected", [
    ("auto", "ru", "ru"), ("auto", None, None), ("uk", "ru", "uk"), ("en", None, "en"), (None, "uk", "uk")])
def test_the_segment_language_is_the_requested_one_unless_it_is_auto(run, requested, detected, expected):
    async def scenario():
        local = Fake("local", remote=False)
        local.script = [Result("x", detected)]
        result = await chain(local).transcribe("/seg.wav", requested, "", seg=1)
        assert result.lang == expected
    run(scenario())


def test_an_explicit_timeout_reaches_the_provider_and_the_default_does_not(run):
    async def scenario():
        local = Fake("local", remote=False)
        backend = chain(local)
        await backend.transcribe("/seg.wav", "en", "", seg=1)
        await backend.transcribe("/seg.wav", "en", "", seg=2, timeout=7)
        assert local.calls[0]["timeout"] == 60 and local.calls[1]["timeout"] == 7       # 60 is Fake's own default
    run(scenario())


def test_log_labels_name_the_job_and_segment(run):
    async def scenario():
        lan, local = Fake("lan"), Fake("local", remote=False)
        backend = chain(lan, local)
        backend.start_probe()
        await backend.transcribe("/seg.wav", "en", "", seg=4)
        backend.index = 1
        await backend.transcribe("/seg.wav", "en", "", seg=5)
        assert lan.calls[0]["label"] == "pipeline: gen 71 seg 4 lan"
        assert local.calls[0]["label"] == "pipeline: gen 71 seg 5"
    run(scenario())


def test_a_backend_needs_a_stage():
    with pytest.raises(ValueError):
        Backend([])


# ---------------------------------------------------------------- building the chain from the settings

def put(lw_dirs, name, text):
    (lw_dirs.home / name).write_text(text, encoding="utf-8")


AZURE = AzureConfig(endpoint="https://x.openai.azure.com", deployment="mini", apiKey="k-1")


def test_default_api_json_gives_lan_then_local(lw_dirs):
    stages = build_chain("API")
    assert [type(s) for s in stages] == [WhisperCppProvider, LocalServerProvider]      # no whisper-cli here
    assert [s.name for s in stages] == ["lan", "local"]
    assert stages[0].url == "http://127.0.0.1:8002/inference"
    assert stages[1].url == "http://127.0.0.1:8003/inference" and stages[1].model == "large-v3-turbo"


def test_a_valid_azure_json_adds_the_azure_stage_between_lan_and_local(lw_dirs):
    put(lw_dirs, "azure.json", '{"endpoint":"https://x.openai.azure.com/","deployment":"mini","apiKey":"k-1"}')
    stages = build_chain("API")
    assert [s.name for s in stages] == ["lan", "azure", "local"] and isinstance(stages[1], AzureProvider)


def test_an_invalid_azure_json_is_not_part_of_the_chain(lw_dirs):
    put(lw_dirs, "azure.json", '{"endpoint":"https://evil.example.com","deployment":"mini","apiKey":"k-1"}')
    assert [s.name for s in build_chain("API")] == ["lan", "local"]
    assert "azure: invalid azure.json - skipping cloud fallback" in log_text()


def test_an_explicit_azure_none_means_not_configured_even_when_the_file_exists(lw_dirs):
    put(lw_dirs, "azure.json", '{"endpoint":"https://x.openai.azure.com","deployment":"mini","apiKey":"k-1"}')
    assert [s.name for s in build_chain("API", azure=None)] == ["lan", "local"]
    assert [s.name for s in build_chain("API", azure=AZURE)] == ["lan", "azure", "local"]


def test_an_azure_config_with_an_unusable_key_is_skipped_without_echoing_it(lw_dirs):
    bad = AzureConfig(endpoint="https://x.openai.azure.com", deployment="mini", apiKey="has space")
    assert [s.name for s in build_chain("API", azure=bad)] == ["lan", "local"]
    assert "has space" not in log_text()


def test_the_api_json_provider_list_is_the_chain_in_order(lw_dirs):
    put(lw_dirs, "api.json", '{"providers":[{"kind":"whispercpp","url":"http://127.0.0.1:1/inference"},'
                             '{"kind":"openai","url":"http://127.0.0.1:2/v1/audio/transcriptions"},'
                             '{"kind":"whispercpp","url":"http://127.0.0.1:3/inference"}]}')
    stages = build_chain("API", azure=None)
    assert [s.name for s in stages] == ["lan", "openai", "lan2", "local"]
    assert [type(s) for s in stages[:3]] == [WhisperCppProvider, OpenAIProvider, WhisperCppProvider]


def test_an_empty_provider_list_leaves_azure_then_local_or_just_local(lw_dirs):
    put(lw_dirs, "api.json", '{"providers":[]}')
    assert [s.name for s in build_chain("API", azure=AZURE)] == ["azure", "local"]
    assert [s.name for s in build_chain("API", azure=None)] == ["local"]


def test_a_local_model_gives_only_the_local_stage_and_never_the_remote_ones(lw_dirs):
    stages = build_chain("medium")
    assert [s.name for s in stages] == ["local"] and stages[0].model == "medium"


def test_the_retry_override_reaches_every_http_provider(lw_dirs):
    stages = build_chain("API", azure=AZURE, retry={"base": 0.01})
    assert all(s.retry == {"base": 0.01} for s in stages)


def test_for_job_uses_the_fallback_model_in_api_mode_and_the_pinned_model_otherwise(lw_dirs):
    put(lw_dirs, "api.json", '{"local":{"fallback_model":"base.en"}}')
    api_job = Backend.for_job("API", gen=9, azure=None)
    assert api_job.gen == 9 and api_job.model == "base.en" and api_job.name is None
    pinned = Backend.for_job("medium")
    assert pinned.model == "medium" and pinned.name == "local" and pinned.waiting == 0


def test_for_job_snapshots_the_settings_at_creation(lw_dirs):
    put(lw_dirs, "api.json", '{"providers":[{"kind":"whispercpp","url":"http://127.0.0.1:1/inference"}]}')
    job = Backend.for_job("API", azure=None)
    put(lw_dirs, "api.json", '{"providers":[{"kind":"whispercpp","url":"http://127.0.0.1:2/inference"}]}')
    assert job.stages[0].url == "http://127.0.0.1:1/inference"
    assert Backend.for_job("API", azure=None).stages[0].url == "http://127.0.0.1:2/inference"


def test_fake_cli_is_used_when_whisper_cli_is_configured(lw_dirs, tmp_path):
    put(lw_dirs, "api.json", '{"local":{"whisper_cli":"%s","models_dir":"%s"}}' % (tmp_path / "wc", tmp_path / "models"))
    stages = build_chain("API", azure=None)
    assert isinstance(stages[-1], LocalCliProvider)
    assert stages[-1].model_path == str(tmp_path / "models" / "ggml-large-v3-turbo.bin")
    assert config.API_MODEL == "API"
