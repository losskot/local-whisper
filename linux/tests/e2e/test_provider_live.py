"""WhisperCppProvider against the real bare whisper server on 127.0.0.1:8003 (marker `server`).

Port 8002 is the owner's archive proxy: it archives every request and may forward audio
to cloud back ends, so no test may touch it. A fixture records every TCP connection the
test opens and the tests assert that port 8003 is the only one used.
"""

import socket
from pathlib import Path

import pytest

from localwhisper import netutil
from localwhisper.providers import WhisperCppProvider, provider_from_spec
from localwhisper.textproc import is_noise, normalize_text, post_process
from tests.unit.mockhttp import closed_port

pytestmark = pytest.mark.server

AUDIO = Path(__file__).resolve().parents[1] / "audio"
URL = "http://127.0.0.1:8003/inference"
HELLO = "Hello world, this is a test of the local dictation system."


@pytest.fixture
def provider():
    return provider_from_spec("whispercpp:" + URL)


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
def posts(monkeypatch):
    """The (url, fields) of every multipart POST the provider sends."""
    seen = []
    real = netutil.post_multipart

    def spy(url, fields, files, *args, **kwargs):
        seen.append((url, dict(fields)))
        return real(url, fields, files, *args, **kwargs)

    monkeypatch.setattr(netutil, "post_multipart", spy)
    return seen


def only_port_8003(connections):
    ports = {port for _host, port in connections}
    assert 8002 not in ports
    assert ports == {8003}


def test_en_hello_text_and_request(run, provider, connections, posts):
    result = run(provider.transcribe(AUDIO / "en_hello.wav", "en", "", 60))
    assert normalize_text(result.text) == HELLO
    assert result.lang == "en"
    (url, fields), = posts
    assert url == URL
    assert fields["language"] == "en" and fields["temperature"] == "0" and fields["response_format"] == "verbose_json"
    assert "prompt" not in fields
    only_port_8003(connections)


def test_health_probe(run, provider, connections):
    assert run(provider.probe()) is True
    assert run(WhisperCppProvider(f"http://127.0.0.1:{closed_port()}/inference").probe()) is False
    assert 8002 not in {port for _host, port in connections}


@pytest.mark.parametrize("name,lang,expected,code", [
    ("ru_hello", "ru", "проверка системы локальной диктовки", "ru"),
    ("uk_hello", "uk", "перевірка системи локальної диктовки", "uk"),
    ("uk_hello", "auto", "перевірка системи локальної диктовки", "uk"),
])
def test_cyrillic_and_auto_detection(run, provider, connections, name, lang, expected, code):
    result = run(provider.transcribe(AUDIO / f"{name}.wav", lang, "", 60))
    assert expected in normalize_text(result.text)
    assert result.lang == code
    only_port_8003(connections)


@pytest.mark.parametrize("name,lang", [("silence_5s", "en"), ("silence_5s", "ru"), ("silence_5s", "uk"),
                                       ("silence_noise_5s", "en")])
def test_silence_comes_back_as_noise(run, provider, name, lang):
    result = run(provider.transcribe(AUDIO / f"{name}.wav", lang, "", 60))
    assert is_noise(result.text)


def test_fillers_survive_the_server_and_are_removed_by_post_processing(run, provider):
    result = run(provider.transcribe(AUDIO / "en_filler.wav", "en", "", 60))
    assert post_process(result.text) == ", so I think, , we should ship it on Friday."


def test_prompt_is_a_literal_form_string(run, provider, posts):
    result = run(provider.transcribe(AUDIO / "en_hello.wav", "en", "@/etc/hostname <not a file", 60))
    assert normalize_text(result.text) == HELLO
    assert posts[0][1]["prompt"] == "@/etc/hostname <not a file"
