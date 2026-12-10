"""Text processing, hallucination filter and provider error messages (SPEC 7, Appendix C).

`M:n` cites lines of hammerspoon/init.lua at 6321b2c. The Lua functions work on bytes
in the C locale, which is the contract the golden vectors were produced with, so this
module does not use `\\s`, `\\b`, `str.lower()` or `str.upper()` where the Lua does:

  * whitespace is exactly the six ASCII characters of C `isspace` (Lua `%s`); a no-break
    space or U+2028 is a letter-like character, not whitespace;
  * "word" characters around a filler are ASCII letters and digits only (Lua `%w`), so a
    filler next to a Cyrillic letter or an underscore counts as standalone;
  * lower-casing and the capitalisation of the first letter touch ASCII only (`K` the
    Kelvin sign and `I` with a dot lower-case to ASCII in Python, not in Lua).

tests/oracle/test_textproc_oracle.py runs these functions against the upstream Lua.
"""

import errno
import os
import re
import socket
import ssl
import urllib.error
from pathlib import Path

from . import paths
from .log import log

WS = " \t\n\r\f\v"                       # Lua %s in the C locale
_WS_RUN = re.compile(r"[ \t\n\r\f\v]+")
_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _ascii_lower(s: str) -> str:
    """Lua string.lower in the C locale."""
    return s.translate(_ASCII_LOWER)


def _trim(s: str) -> str:
    return s.strip(WS)


# ---------------------------------------------------------------- normalizeText, postProcess

def normalize_text(s) -> str:
    """Every whitespace run becomes one space, both ends trimmed (M:362-364)."""
    return _WS_RUN.sub(" ", s or "").strip(" ")


# Lua %f[%w]x%f[%W]: the match is neither preceded nor followed by an ASCII letter or digit.
_BEFORE = r"(?<![0-9A-Za-z])"
_AFTER = r"(?![0-9A-Za-z])"
_FILLERS = (
    re.compile(_BEFORE + r"[Uu]m" + _AFTER),
    re.compile(_BEFORE + r"[Uu]h" + _AFTER),
    re.compile(_BEFORE + r"[Hh][Mm][Mm]+" + _AFTER),
    re.compile(_BEFORE + r"[Ll]ike,[ \t\n\r\f\v]*"),      # the comma form only
)

# Linux counterpart of the Mac bundle-id set (M:367-377; SPEC 7.3): terminals and code
# editors, matched case-insensitively against any identifier of the focused window.
NO_CAPITALIZE_APPS = frozenset(s.lower() for s in (
    "gnome-terminal-server", "org.gnome.Terminal", "org.gnome.Ptyxis", "ptyxis", "kitty",
    "alacritty", "foot", "wezterm", "org.wezfurlong.wezterm", "konsole", "xterm", "tilix",
    "com.gexperts.Tilix", "terminator", "guake",
    "code", "code-url-handler", "vscodium", "cursor", "sublime_text", "dev.zed.Zed", "zed",
    "atom", "org.gnome.Builder", "emacs", "gvim",
))
NO_CAPITALIZE_PREFIXES = ("jetbrains-",)
NO_CAPITALIZE_FILE = "no_capitalize"
_APP_ID_KEYS = ("app_id", "wm_class", "desktop_id", "atspi_name", "app_name")


def _app_ids(app):
    """Identifiers of the focused app: a string, an iterable of strings, a mapping (the
    `focus.get` result: app_id, wm_class, ...) or an object with those attributes."""
    if app is None:
        return []
    if isinstance(app, str):
        return [app]
    if isinstance(app, dict):
        values = [app.get(k) for k in _APP_ID_KEYS]
    elif isinstance(app, (list, tuple, set, frozenset)):
        values = list(app)
    else:
        values = [getattr(app, k, None) for k in _APP_ID_KEYS]
    return [v for v in values if isinstance(v, str)]


def _norm_app_id(ident: str) -> str:
    ident = ident.strip().lower()
    return ident[:-len(".desktop")] if ident.endswith(".desktop") else ident


_FILE_CACHE = {}


def _read_cached(path, parse):
    """parse(text) of a settings file, cached until its mtime or size changes. A missing
    or unreadable file parses as empty (the Mac reads files at use time and caches nothing,
    so a manual edit takes effect on the next call; the cache only saves the parsing)."""
    path = str(path)
    try:
        st = os.stat(path)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        _FILE_CACHE.pop(path, None)
        return parse("", path)
    hit = _FILE_CACHE.get(path)
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    value = parse(text, path)
    _FILE_CACHE[path] = (key, value)
    return value


def _list_lines(text: str):
    """Non-empty lines of a list file, `#` comment lines dropped."""
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            yield line


def _parse_no_capitalize(text, _path):
    exact, prefixes = set(), []
    for line in _list_lines(text):
        ident = _norm_app_id(line)
        if ident.endswith("*"):
            prefixes.append(ident[:-1])
        else:
            exact.add(ident)
    return frozenset(exact), tuple(prefixes)


def is_no_capitalize_app(app) -> bool:
    """True when the focused app is a terminal or code editor (SPEC 7.3)."""
    ids = [_norm_app_id(i) for i in _app_ids(app)]
    ids = [i for i in ids if i]
    if not ids:
        return False
    user_exact, user_prefixes = _read_cached(paths.lw_home() / NO_CAPITALIZE_FILE, _parse_no_capitalize)
    prefixes = NO_CAPITALIZE_PREFIXES + user_prefixes
    return any(i in NO_CAPITALIZE_APPS or i in user_exact or i.startswith(prefixes) for i in ids)


def post_process(text, app_id=None) -> str:
    """Filler removal, whitespace clean-up and first-letter capitalisation (M:381-400).

    The quirks of SPEC 7.1 are the contract: "Um." becomes ".", "um_x and (um) and um-"
    becomes "_x and () and -". `app_id` names the focused app (see is_no_capitalize_app);
    in a terminal or code editor the first letter is left alone."""
    text = _trim(text or "")
    if text == "":
        return text
    for pattern in _FILLERS:
        text = pattern.sub("", text)
    text = _trim(_WS_RUN.sub(" ", text))
    if text and "a" <= text[0] <= "z" and not is_no_capitalize_app(app_id):
        text = text[0].upper() + text[1:]
    return text


# ---------------------------------------------------------------- hallucination filter

HALLUCINATIONS = (                                  # M:121-128
    "you", "thank you", "thanks for watching", "thanks for listening",
    "bye", "goodbye", "the end", "thank you for watching",
    "subscribe", "like and subscribe", "see you", "you.",
    "(applause)", "(keyboard clicking)", "(typing)", "(silence)",
    "(soft music)", "(lighter clicking)", "(applauding)",
    "[BLANK_AUDIO]", "[silence]",
)
_HALLUCINATION_SET = frozenset(_ascii_lower(h) for h in HALLUCINATIONS)
_TRAILING_STOPS = re.compile(r"[.!?]+\Z")
_BRACKETED = re.compile(r"\[.*\]\Z|\(.*\)\Z", re.DOTALL)   # ^%[.*%]$ and ^%(.*%)$ (greedy, dot-all)


def is_hallucination(text) -> bool:
    """The Mac filter (M:402-412): the whole text, case-insensitively and with or without
    trailing .!?, is a listed phrase, or the text is wrapped in one pair of brackets or
    parentheses (so "(a) b (c)" counts)."""
    lower = _trim(_ascii_lower(text or ""))
    stripped = _TRAILING_STOPS.sub("", lower)
    if stripped in _HALLUCINATION_SET or lower in _HALLUCINATION_SET:
        return True
    return _BRACKETED.match(lower) is not None


EXTRA_HALLUCINATIONS_FILE = Path(__file__).with_name("data") / "hallucinations_extra.txt"
USER_HALLUCINATIONS_FILE = "hallucinations.txt"
_EDGE_PUNCT = ".!?…\"'»”)]«“ "          # what the server strips before a regex whole-match


def _canonical(text: str) -> str:
    """Case, punctuation and ё/е ignored; words joined by single spaces."""
    text = text.lower().replace("ё", "е")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _parse_hallucinations(text, path):
    """One phrase per line; `re:` starts a case-insensitive regex that must match the whole
    text (surrounding punctuation ignored). The format of the server's whole.txt."""
    phrases, patterns = set(), []
    for line in _list_lines(text):
        if line.startswith("re:"):
            try:
                patterns.append(re.compile(line[3:], re.IGNORECASE))
            except re.error as exc:
                log(f"textproc: bad pattern in {Path(path).name}: {line[3:]!r}: {exc}")
        else:
            canon = _canonical(line)
            if canon:
                phrases.add(canon)
    return frozenset(phrases), tuple(patterns)


def _extra_lists():
    shipped = _read_cached(EXTRA_HALLUCINATIONS_FILE, _parse_hallucinations)
    user = _read_cached(paths.lw_home() / USER_HALLUCINATIONS_FILE, _parse_hallucinations)
    return shipped[0] | user[0], shipped[1] + user[1]


def is_noise(text) -> bool:
    """is_hallucination, plus the extension of SPEC 7.2: no letter or digit at all (".",
    "..."), a whole-text match of the shipped list data/hallucinations_extra.txt or of
    LW_HOME/hallucinations.txt, ignoring case and punctuation. The empty text is noise."""
    text = text or ""
    if is_hallucination(text):
        return True
    if not any(ch.isalnum() for ch in text):
        return True
    phrases, patterns = _extra_lists()
    if _canonical(text) in phrases:
        return True
    edge = text.strip().strip(_EDGE_PUNCT)
    return any(p.fullmatch(edge) for p in patterns)


# ---------------------------------------------------------------- API response text

_LANG_CODES = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es",
    "russian": "ru", "korean": "ko", "french": "fr", "japanese": "ja",
    "portuguese": "pt", "turkish": "tr", "polish": "pl", "catalan": "ca",
    "dutch": "nl", "arabic": "ar", "swedish": "sv", "italian": "it",
    "indonesian": "id", "hindi": "hi", "finnish": "fi", "vietnamese": "vi",
    "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms",
    "czech": "cs", "romanian": "ro", "danish": "da", "hungarian": "hu",
    "tamil": "ta", "norwegian": "no", "thai": "th", "urdu": "ur",
    "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt", "latin": "la",
    "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk",
    "telugu": "te", "persian": "fa", "latvian": "lv", "bengali": "bn",
    "serbian": "sr", "azerbaijani": "az", "slovenian": "sl", "kannada": "kn",
    "estonian": "et", "macedonian": "mk", "breton": "br", "basque": "eu",
    "icelandic": "is", "armenian": "hy", "nepali": "ne", "mongolian": "mn",
    "bosnian": "bs", "kazakh": "kk", "albanian": "sq", "swahili": "sw",
    "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si",
    "khmer": "km", "shona": "sn", "yoruba": "yo", "somali": "so",
    "afrikaans": "af", "occitan": "oc", "georgian": "ka", "belarusian": "be",
    "tajik": "tg", "sindhi": "sd", "gujarati": "gu", "amharic": "am",
    "yiddish": "yi", "lao": "lo", "uzbek": "uz", "faroese": "fo",
    "haitian creole": "ht", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn",
    "maltese": "mt", "sanskrit": "sa", "luxembourgish": "lb", "myanmar": "my",
    "tibetan": "bo", "tagalog": "tl", "malagasy": "mg", "assamese": "as",
    "tatar": "tt", "hawaiian": "haw", "lingala": "ln", "hausa": "ha",
    "bashkir": "ba", "javanese": "jw", "sundanese": "su", "cantonese": "yue",
}


def normalize_api_lang(lang):
    """Full lower-case language name to ISO code (M:572-598); unknown values pass through
    lower-cased, nothing stays nothing."""
    if not isinstance(lang, str):
        return None
    lang = _ascii_lower(lang)
    return _LANG_CODES.get(lang, lang)


def join_api_text(decoded) -> str:
    """Text of a verbose_json response (M:624-635). The segment texts are concatenated with
    no separator because the server cuts a segment mid-word and a real word boundary brings
    its own leading space; with no usable segment, `text` with every CR and LF removed."""
    if not isinstance(decoded, dict):
        return ""
    segments = decoded.get("segments")
    if isinstance(segments, list) and segments:
        parts = [seg["text"] for seg in segments if isinstance(seg, dict) and isinstance(seg.get("text"), str)]
        if parts:
            return "".join(parts)
    text = decoded.get("text")
    return re.sub(r"[\r\n]+", "", text) if isinstance(text, str) else ""


_TIMESTAMP_SPAN = re.compile(r"\[[^\]]*\]")


def strip_timestamps(s) -> str:
    """whisper-cli output without its `[00:00:00.000 --> 00:00:01.000]` markers, trimmed,
    whitespace collapsed (stripTimestamps, M:2023-2026)."""
    return _WS_RUN.sub(" ", _TIMESTAMP_SPAN.sub("", s or "").strip(WS))


# ---------------------------------------------------------------- provider error messages

CURL_ERROR_MESSAGES = {                               # M:555-561
    6: "host not found",
    7: "connection refused",
    22: "server returned an error",
    28: "request timed out",
    35: "SSL error",
}


def curl_error_message(code, err="") -> str:
    """Message for a curl exit code, `: <stderr>` appended when stderr is not blank (M:562-567)."""
    msg = CURL_ERROR_MESSAGES.get(code) or f"curl error {code}"
    err = (err or "").rstrip(WS)
    return f"{msg}: {err}" if err else msg


def _one_line(s) -> str:
    return " ".join(str(s).split())


def provider_error_message(error, detail="") -> str:
    """The text shown on the overlay and in notifications as `API error: <msg>` (SPEC 6.2).

    `error` is an exception, an HTTP status (100 or more) or a curl exit code (below 100).
    The five Mac messages are `host not found`, `connection refused`, `server returned an
    error`, `request timed out` and `SSL error`; anything else is `request error: <detail>`
    (a curl code without a table entry is `curl error N`). A non-empty `detail` is appended
    as `: <detail>` as the Mac appends curl's stderr, and an HTTP status without a detail
    gets `: HTTP <status>`. An exception that already carries a final `.message` and a
    `.kind` (netutil.ProviderError) returns that message unchanged."""
    if isinstance(error, int) and not isinstance(error, bool):
        if error < 100:
            return curl_error_message(error, detail)
        return f"{CURL_ERROR_MESSAGES[22]}: {detail or f'HTTP {error}'}"
    if isinstance(error, BaseException):
        ready, kind = getattr(error, "message", None), getattr(error, "kind", None)
        if isinstance(ready, str) and ready and isinstance(kind, str):
            return ready
        if isinstance(error, urllib.error.HTTPError):
            return provider_error_message(error.code, detail)
        if isinstance(error, urllib.error.URLError):
            reason = error.reason
            if isinstance(reason, BaseException):
                return provider_error_message(reason, detail)
            return provider_error_message(_one_line(reason), detail)
        code = None
        if isinstance(error, ssl.SSLError):
            code = 35
        elif isinstance(error, socket.gaierror):
            code = 6
        elif isinstance(error, ConnectionRefusedError) or getattr(error, "errno", None) == errno.ECONNREFUSED:
            code = 7
        elif isinstance(error, TimeoutError):          # socket.timeout and asyncio.TimeoutError are aliases
            code = 28
        if code is not None:
            return curl_error_message(code, detail)
        cause = error.__cause__ or error.__context__
        if cause is not None and not str(error):
            return provider_error_message(cause, detail)
        detail = detail or _one_line(error) or type(error).__name__
        return f"request error: {detail}"
    detail = detail or (_one_line(error) if error is not None else "")
    return f"request error: {detail}" if detail else "request error"
