"""The backend chain against the real bare whisper server on 127.0.0.1:8003 (marker `server`).

The first stage of every chain here is dead (a closed loopback port, or a mock server that
answers /health but fails /inference), `local.server_url` is the real server, and the segment
must come back as the en_hello sentence. Port 8002 is the owner's archive proxy: a fixture
records every TCP connection and the tests assert that it is never used.
"""

import json
import socket
from pathlib import Path

import pytest

from localwhisper import paths
from localwhisper.config import AzureConfig
from localwhisper.providers import Backend, Result
from localwhisper.textproc import normalize_text
from tests.unit.mockhttp import MockServer, Reply, closed_port

pytestmark = pytest.mark.server

AUDIO = Path(__file__).resolve().parents[1] / "audio"
LOCAL_URL = "http://127.0.0.1:8003/inference"
HELLO = "Hello world, this is a test of the local dictation system."
FAST = {"base": 0.01, "cap": 0.05}


@pytest.fixture
def connections(monkeypatch):
    """Every (host, port) a TCP socket connects to during the test."""
    seen = []
    real = socket.socket.connect

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            seen.append(tuple(address[:2]))
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return seen


@pytest.fixture
def no_whisper_cli(monkeypatch, tmp_path):
    """Local mode must use the server even if the developer machine had a whisper-cli."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))


def configure(lw_dirs, first_url):
    (lw_dirs.home / "api.json").write_text(json.dumps({
        "providers": [{"kind": "whispercpp", "url": first_url, "health_url": first_url.rsplit("/", 1)[0] + "/health"}],
        "local": {"server_url": LOCAL_URL},
    }))


def log_text():
    return paths.log_file().read_text(encoding="utf-8")


def never_8002(connections):
    ports = {port for _host, port in connections}
    assert 8002 not in ports and 8003 in ports


async def one_segment(backend, name="en_hello", lang="en", **kw):
    backend.start_probe()
    return await backend.transcribe(AUDIO / f"{name}.wav", lang, "", seg=1, **kw)


def test_a_dead_first_provider_falls_to_the_local_server_and_returns_the_hello_sentence(run, lw_dirs, connections, no_whisper_cli):
    configure(lw_dirs, f"http://127.0.0.1:{closed_port()}/inference")
    backend = Backend.for_job("API", gen=1, azure=None, retry=FAST)
    result = run(one_segment(backend))
    assert backend.name == "local" and backend.probe_count == 1
    assert isinstance(result, Result) and result.text == HELLO and result.lang == "en"
    assert "pipeline: gen 1 selected local" in log_text()
    never_8002(connections)


def test_a_first_provider_that_is_healthy_but_fails_the_request_falls_down_and_still_transcribes(run, lw_dirs, connections, no_whisper_cli):
    with MockServer(default=Reply(500, body=b"boom")) as lan:
        configure(lw_dirs, lan.url())
        backend = Backend.for_job("API", gen=2, azure=None, retry=FAST)
        submitted = []
        result = run(one_segment(backend, on_submit=lambda: submitted.append(1)))
        lan_posts = [r for r in lan.requests if r.method == "POST"]
    assert len(lan_posts) == 3                                    # the original try and two retries (netutil)
    assert backend.name == "local" and submitted == [1]
    assert normalize_text(result.text) == HELLO
    text = log_text()
    assert "pipeline: gen 2 selected lan" in text
    assert "pipeline: gen 2 seg 1 lan failed: server returned an error: HTTP 500 - using local" in text
    never_8002(connections)


def test_the_whole_chain_lan_azure_local_ends_at_the_real_server(run, lw_dirs, connections, no_whisper_cli):
    with MockServer(default=Reply(503, body=b"down")) as lan, MockServer(default=Reply(401, body=b"denied")) as azure:
        configure(lw_dirs, lan.url())
        cfg = AzureConfig(endpoint=azure.origin, deployment="mini", apiKey="fake-key-1")
        backend = Backend.for_job("API", gen=3, azure=cfg, retry=FAST)
        result = run(one_segment(backend))
        assert [p.name for p in backend.stages] == ["lan", "azure", "local"]
        assert any(r.method == "POST" for r in azure.requests)
    assert backend.name == "local" and normalize_text(result.text) == HELLO
    text = log_text()
    assert "seg 1 lan failed" in text and "seg 1 azure failed: server returned an error: HTTP 401 - using local" in text
    assert "fake-key-1" not in text
    never_8002(connections)


def test_auto_language_through_the_chain_reports_the_detected_language(run, lw_dirs, connections, no_whisper_cli):
    configure(lw_dirs, f"http://127.0.0.1:{closed_port()}/inference")
    backend = Backend.for_job("API", azure=None, retry=FAST)
    result = run(one_segment(backend, "uk_hello", "auto"))
    assert result.lang == "uk" and "перевірка системи локальної диктовки" in result.text
    never_8002(connections)


def test_a_local_model_name_goes_straight_to_the_local_server_without_a_probe(run, lw_dirs, connections, no_whisper_cli):
    configure(lw_dirs, f"http://127.0.0.1:{closed_port()}/inference")
    backend = Backend.for_job("medium", azure=None, retry=FAST)       # no ggml file exists; the server ignores the model
    result = run(one_segment(backend))
    assert backend.probe_count == 0 and backend.name == "local" and normalize_text(result.text) == HELLO
    never_8002(connections)
