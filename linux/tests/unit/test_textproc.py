"""textproc: SPEC 7 and Appendix C vectors, the Linux extensions, error messages."""

import errno
import socket
import ssl
import urllib.error

import pytest

from localwhisper import paths
from localwhisper import textproc as tp
from localwhisper.textproc import (is_hallucination, is_noise, join_api_text, normalize_api_lang, normalize_text,
                                   post_process)

TERMINAL = "gnome-terminal-server"


# ---------------------------------------------------------------- Appendix C, postProcess

@pytest.mark.parametrize("text,app,expected", [
    ("Um, so I think, uh, we should ship it on Friday.", None, ", so I think, , we should ship it on Friday."),
    ("hello world", None, "Hello world"),
    ("hello world", TERMINAL, "hello world"),
    ("  hmm  well, like, it works  ", None, "Well, it works"),
    ("привет мир", None, "привет мир"),
    ("um", None, ""),
    ("Hmmm okay", None, "Okay"),
    ("umbrella and uhura", None, "Umbrella and uhura"),
    ("so, like, you know", None, "So, you know"),
    ("Like, wow", None, "Wow"),
    ("the album is great", None, "The album is great"),
    ("Um.", None, "."),
    ("hello   world\nnew line", None, "Hello world new line"),
    ("um_x and (um) and um-", None, "_x and () and -"),
    ("ум это uh по-русски", None, "ум это по-русски"),
])
def test_post_process_golden_vectors(text, app, expected):
    assert post_process(text, app) == expected


def test_post_process_edge_inputs():
    assert post_process("") == ""
    assert post_process("   \n\t ") == ""
    assert post_process(None) == ""
    assert post_process("Hello") == "Hello"
    assert post_process("уже есть") == "уже есть"          # a Cyrillic first letter is never touched
    assert post_process("éa") == "éa"                        # nor is a non-ASCII lower-case letter
    assert post_process("1st place") == "1st place"
    assert post_process("um hello") == "Hello"               # capitalised after the filler is gone


def test_post_process_filler_boundaries_are_ascii_only():
    assert post_process("umбрелла") == "брелла"              # Cyrillic next to a filler: standalone
    assert post_process("um1 uh2 hmm3") == "Um1 uh2 hmm3"
    assert post_process("a um b") == "A b"
    assert post_process("a_um_b") == "A__b"                  # an underscore is not a word character here
    assert post_process("um,") == ","
    assert post_process("likely, like, so") == "Likely, so"
    assert post_process("hm hmm hmmmmm") == "Hm"
    assert post_process("like\t\n ,x") == "Like ,x"             # only the comma-after form is a filler
    assert post_process("Like,\n\tx") == "X"


def test_post_process_whitespace_is_ascii_only():
    assert post_process("a  b") == "A  b"
    assert post_process(" um") == " "
    assert post_process("a \x0b\x0c b") == "A b"
    assert post_process(" um ") == "  "


# ---------------------------------------------------------------- normalizeText, joinApiText

def test_normalize_text():
    assert normalize_text("  a   b \n c  ") == "a b c"
    assert normalize_text("") == ""
    assert normalize_text(None) == ""
    assert normalize_text(" a ") == " a "
    assert normalize_text("a\r\n\r\nb\vc\fd") == "a b c d"


def test_join_api_text_golden_vectors():
    assert join_api_text({"segments": [{"text": " Hello wor"}, {"text": "ld. How are"}, {"text": " you?"}]}) \
        == " Hello world. How are you?"
    assert join_api_text({"segments": [], "text": "a\nb\r\nc"}) == "abc"
    assert join_api_text({"text": "no segments\n"}) == "no segments"
    assert join_api_text({"segments": [{"text": "x"}, {"notext": 1}, {"text": "y"}], "text": "zzz"}) == "xy"


def test_join_api_text_odd_shapes():
    assert join_api_text({}) == ""
    assert join_api_text({"segments": "abc", "text": "t"}) == "t"
    assert join_api_text({"segments": {"a": 1}, "text": "t"}) == "t"
    assert join_api_text({"segments": ["x", 1, None, {"text": 5}], "text": "fallback"}) == "fallback"
    assert join_api_text({"segments": [{"text": ""}]}) == ""
    assert join_api_text({"segments": [{"text": ""}], "text": "ignored"}) == ""
    assert join_api_text({"text": 5}) == ""
    assert join_api_text(None) == ""
    assert join_api_text([]) == ""


# ---------------------------------------------------------------- Appendix C, isHallucination

@pytest.mark.parametrize("text", ["You", "Thank you.", "thank you!", "Thank you for watching", "(applause)",
                                  "[BLANK_AUDIO]", "[Music]", "(смех)", "Thanks for watching!!", "you.", "Bye.",
                                  "see you.", "(a) b (c)", "the end", "THE END.", "Subscribe",
                                  "  Thank You.  ", "[blank_audio]", "(typing)", "[]", "()", "[a\nb]"])
def test_is_hallucination_true(text):
    assert is_hallucination(text) is True


@pytest.mark.parametrize("text", ["Hello", "", " ", "Продолжение следует...", "Дякую за перегляд!", "[ foo ] bar",
                                  "thank you very much", "you you", "(open", "close)", "[a] b", "x (a)",
                                  "thank you", "THANKS FOR WATCHINK", ".", "..."])
def test_is_hallucination_false(text):
    assert is_hallucination(text) is False


def test_hallucination_list_is_the_mac_list():
    assert len(tp.HALLUCINATIONS) == 21
    assert "[BLANK_AUDIO]" in tp.HALLUCINATIONS and "you." in tp.HALLUCINATIONS


def test_is_hallucination_lowercases_ascii_only():
    # the Kelvin sign lower-cases to ASCII k in Python but not in Lua
    assert is_hallucination("thanks for watching") is True
    assert is_hallucination("thanKs for watching") is False


# ---------------------------------------------------------------- is_noise (extension)

@pytest.mark.parametrize("text", [".", "...", "", "  ", "\n", "-", "…", "?!", "🦜", "_", "()", "(applause)", "Thank you.",
                                  "Продолжение следует...", "продолжение следует", "Дякую за перегляд!",
                                  "Дякую.", "  дякую  ", "«Дякую!»", "So let's go.", "Amara.org", "Спасибо за просмотр!",
                                  "Веселая музыка", "Спокойная музыка.", "ааааа", "Аааааааа!", "Все спасибо",
                                  "Звонок  в   дверь"])
def test_is_noise_true(text):
    assert is_noise(text) is True


@pytest.mark.parametrize("text", ["Hello", "Hello.", "5", "x", "Дякую всім", "Дякую за допомогу", "so let's go and buy",
                                  "ааа", "аааа", "Продолжение следует в понедельник", "Thank you very much",
                                  "Привіт, світе", "a."])
def test_is_noise_false(text):
    assert is_noise(text) is False


def test_is_noise_is_a_superset_of_is_hallucination():
    for entry in tp.HALLUCINATIONS:
        assert is_noise(entry)
    assert is_noise(None) is True


def test_observed_server_hallucinations_are_noise():
    # SPEC 7.2: what the bare server returned for silence and quiet noise
    for observed in ("Thank you.", "Продолжение следует...", "Дякую за перегляд!", ".", "Дякую."):
        assert is_noise(observed), observed
    assert not is_hallucination("Продолжение следует...")      # the Mac list alone misses them


def test_shipped_list_parses():
    text = tp.EXTRA_HALLUCINATIONS_FILE.read_text(encoding="utf-8")
    phrases, patterns = tp._parse_hallucinations(text, str(tp.EXTRA_HALLUCINATIONS_FILE))
    assert {"продолжение следует", "дякую за перегляд", "дякую"} <= phrases
    assert len(patterns) >= 2
    entries = [l.strip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    plain = [tp._canonical(l) for l in entries if not l.startswith("re:")]
    assert len(plain) == len(set(plain)), "duplicate phrase in hallucinations_extra.txt"
    assert len(phrases) == len(plain)


def test_user_list_is_read_at_use_time(lw_dirs):
    user = lw_dirs.home / "hallucinations.txt"
    assert is_noise("Hello there") is False
    user.write_text("# mine\nhello there\nre:(?:foo|bar)\\d+\n", encoding="utf-8")
    assert is_noise("Hello, there!") is True
    assert is_noise("BAR12.") is True
    assert is_noise("bar") is False
    assert is_noise("hello there friend") is False
    user.write_text("something else entirely\n", encoding="utf-8")
    assert is_noise("Hello there") is False
    assert is_noise("Something else entirely.") is True
    user.unlink()
    assert is_noise("Something else entirely.") is False
    assert is_noise("Дякую") is True                    # the shipped list is still there


def test_user_list_bad_pattern_is_logged_and_skipped(lw_dirs):
    (lw_dirs.home / "hallucinations.txt").write_text("re:(unclosed\ngood phrase\n", encoding="utf-8")
    assert is_noise("good phrase") is True
    assert is_noise("(unclosed") is False                  # parens only: still not a hallucination
    log = paths.log_file().read_text(encoding="utf-8")
    assert "textproc: bad pattern in hallucinations.txt" in log
    assert log.count("bad pattern") == 1                    # parsed once, not per call


def test_user_list_with_invalid_utf8_is_tolerated(lw_dirs):
    (lw_dirs.home / "hallucinations.txt").write_bytes(b"\xff\xfe good \xff\nbad bytes line\n")
    assert is_noise("bad bytes line") is True


# ---------------------------------------------------------------- app-aware capitalisation

@pytest.mark.parametrize("app", ["gnome-terminal-server", "org.gnome.Terminal", "org.gnome.Ptyxis", "ptyxis", "kitty",
                                 "Alacritty", "foot", "wezterm", "org.wezfurlong.wezterm", "konsole", "xterm", "tilix",
                                 "com.gexperts.Tilix", "terminator", "guake", "code", "Code", "code-url-handler",
                                 "vscodium", "cursor", "jetbrains-idea", "JetBrains-pycharm-ce", "jetbrains-",
                                 "sublime_text", "dev.zed.Zed", "zed", "atom", "org.gnome.Builder", "emacs", "gvim",
                                 "org.gnome.Terminal.desktop", "Code.desktop"])
def test_no_capitalize_apps(app):
    assert tp.is_no_capitalize_app(app) is True
    assert post_process("hello", app) == "hello"


@pytest.mark.parametrize("app", [None, "", "  ", "firefox", "org.mozilla.firefox", "gedit", "jetbrains", "codex",
                                 "my-code", "org.gnome.TextEditor", "xterm2"])
def test_capitalising_apps(app):
    assert tp.is_no_capitalize_app(app) is False
    assert post_process("hello", app) == "Hello"


def test_no_capitalize_matches_any_identifier():
    assert tp.is_no_capitalize_app(["firefox", "kitty"]) is True
    assert tp.is_no_capitalize_app(("org.mozilla.firefox", None, "")) is False
    assert tp.is_no_capitalize_app({"app_id": None, "wm_class": "Alacritty", "title": "kitty"}) is True
    assert tp.is_no_capitalize_app({"app_id": "org.gnome.Nautilus", "wm_class": "Nautilus", "title": "kitty"}) is False

    class Sig:
        app_id = None
        wm_class = "foot"

    assert tp.is_no_capitalize_app(Sig()) is True
    assert post_process("hello", {"wm_class": "XTerm"}) == "hello"


def test_no_capitalize_user_file(lw_dirs):
    user = lw_dirs.home / "no_capitalize"
    assert post_process("hello", "org.example.Notes") == "Hello"
    user.write_text("# editors\norg.example.Notes\nmyide-*\n\n", encoding="utf-8")
    assert post_process("hello", "org.example.notes") == "hello"
    assert post_process("hello", "MyIDE-Ultimate") == "hello"
    assert post_process("hello", "org.example.Other") == "Hello"
    user.write_text("something.else\n", encoding="utf-8")
    assert post_process("hello", "org.example.Notes") == "Hello"
    assert post_process("hello", "kitty") == "hello"           # the built-in set stays
    user.unlink()
    assert post_process("hello", "something.else") == "Hello"


# ---------------------------------------------------------------- normalizeApiLang, strip_timestamps

def test_normalize_api_lang():
    assert normalize_api_lang("russian") == "ru"
    assert normalize_api_lang("Russian") == "ru"
    assert normalize_api_lang("UKRAINIAN") == "uk"
    assert normalize_api_lang("english") == "en"
    assert normalize_api_lang("haitian creole") == "ht"
    assert normalize_api_lang("cantonese") == "yue"
    assert normalize_api_lang("hawaiian") == "haw"
    assert normalize_api_lang("ru") == "ru"                  # unknown values pass through
    assert normalize_api_lang("Klingon") == "klingon"        # ... lower-cased
    assert normalize_api_lang("") == ""
    assert normalize_api_lang(None) is None
    assert normalize_api_lang(5) is None
    assert normalize_api_lang("Korean") == "Korean"


def test_language_table_size():
    assert len(tp._LANG_CODES) == 100
    assert all(k == k.lower() for k in tp._LANG_CODES)


def test_strip_timestamps():
    assert tp.strip_timestamps("[00:00:00.000 --> 00:00:01.000]   Hello  there.\n") == "Hello there."
    assert tp.strip_timestamps("[00:00:00.000 --> 00:00:02.000]  a\n[00:00:02.000 --> 00:00:03.000]  b\n") == "a b"
    assert tp.strip_timestamps("no stamps") == "no stamps"
    assert tp.strip_timestamps("[unclosed") == "[unclosed"
    assert tp.strip_timestamps("") == ""
    assert tp.strip_timestamps(None) == ""
    assert tp.strip_timestamps("[BLANK_AUDIO]") == ""
    assert tp.strip_timestamps("x [multi\nline] y") == "x y"


# ---------------------------------------------------------------- error messages

def test_curl_error_message():
    assert tp.curl_error_message(6) == "host not found"
    assert tp.curl_error_message(7) == "connection refused"
    assert tp.curl_error_message(22) == "server returned an error"
    assert tp.curl_error_message(28) == "request timed out"
    assert tp.curl_error_message(35) == "SSL error"
    assert tp.curl_error_message(56) == "curl error 56"
    assert tp.curl_error_message(7, "curl: (7) Failed to connect\n") == "connection refused: curl: (7) Failed to connect"
    assert tp.curl_error_message(7, "   \n") == "connection refused"
    assert tp.curl_error_message(7, None) == "connection refused"


class Ready(Exception):
    """Shape of netutil.ProviderError: a kind and a final message."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind, self.message = kind, message


@pytest.mark.parametrize("error,expected", [
    (socket.gaierror(-2, "Name or service not known"), "host not found"),
    (ConnectionRefusedError(111, "Connection refused"), "connection refused"),
    (OSError(errno.ECONNREFUSED, "Connection refused"), "connection refused"),
    (TimeoutError("timed out"), "request timed out"),
    (socket.timeout("timed out"), "request timed out"),
    (ssl.SSLError(1, "bad record mac"), "SSL error"),
    (ssl.SSLCertVerificationError(1, "certificate verify failed"), "SSL error"),
    (urllib.error.HTTPError("http://x/", 503, "Service Unavailable", {}, None), "server returned an error: HTTP 503"),
    (urllib.error.URLError(socket.gaierror(-2, "x")), "host not found"),
    (urllib.error.URLError(ConnectionRefusedError(111, "x")), "connection refused"),
    (urllib.error.URLError(TimeoutError("t")), "request timed out"),
    (urllib.error.URLError("weird\nthing"), "request error: weird thing"),
    (ValueError("bad\n  thing"), "request error: bad thing"),
    (RuntimeError(), "request error: RuntimeError"),
    (ConnectionResetError(104, "Connection reset by peer"), "request error: [Errno 104] Connection reset by peer"),
    (Ready("refused", "connection refused: after 3 tries"), "connection refused: after 3 tries"),
    (7, "connection refused"),
    (28, "request timed out"),
    (56, "curl error 56"),
    (503, "server returned an error: HTTP 503"),
    (404, "server returned an error: HTTP 404"),
    (None, "request error"),
    ("odd text", "request error: odd text"),
])
def test_provider_error_message(error, expected):
    assert tp.provider_error_message(error) == expected


def test_provider_error_message_detail_and_chain():
    assert tp.provider_error_message(7, "curl: (7) refused") == "connection refused: curl: (7) refused"
    assert tp.provider_error_message(503, "slow down") == "server returned an error: slow down"
    assert tp.provider_error_message(ConnectionRefusedError(), "127.0.0.1:8003") == "connection refused: 127.0.0.1:8003"
    assert tp.provider_error_message(ValueError("x"), "while uploading") == "request error: while uploading"

    try:
        try:
            raise socket.gaierror(-2, "Name or service not known")
        except OSError as inner:
            raise RuntimeError() from inner
    except RuntimeError as wrapped:
        assert tp.provider_error_message(wrapped) == "host not found"
    try:
        try:
            raise socket.gaierror(-2, "x")
        except OSError as inner:
            raise RuntimeError("upload failed") from inner
    except RuntimeError as wrapped:
        assert tp.provider_error_message(wrapped) == "request error: upload failed"
    assert tp.provider_error_message(True) == "request error: True"
