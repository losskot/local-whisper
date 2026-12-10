"""Differential test: textproc against the upstream Lua (hammerspoon/init.lua at 6321b2c).

The Lua functions run in the system liblua5.3 through ctypes (tests/oracle/lua_oracle.py,
ARCHITECTURE 9.2) and are fed the same inputs as the Python port: every golden vector of SPEC
Appendix C plus thousands of seeded random strings built from the awkward material
(fillers glued to letters, underscores, brackets, Cyrillic, ASCII look-alikes such as the Kelvin sign,
no-break spaces, NUL, CR/LF, runs of punctuation).
"""

import random
import string

import pytest

from localwhisper import textproc as tp
from tests.oracle import lua_oracle as lo

pytestmark = pytest.mark.oracle

SEED = 20261210
N_RANDOM = 3000
LUA_TERMINAL = "com.apple.Terminal"         # a no-capitalise app in the Mac table
LINUX_TERMINAL = "gnome-terminal-server"    # its Linux counterpart


@pytest.fixture(scope="module")
def lua():
    if not lo.commit_available():
        pytest.skip(f"reference Lua not available: needs git history with {lo.MAC_COMMIT}")
    state = lo.text_state()
    yield state
    state.close()


# ---------------------------------------------------------------- input generators

FILLERS = ["um", "Um", "UM", "uM", "uh", "Uh", "UH", "hmm", "Hmm", "HMM", "hmmm", "Hmmmm", "hm", "hmmx",
           "like,", "Like,", "LIKE,", "like", "likes,", "unlike,", "like ,", "umm", "uhh", "umbrella",
           "uhura", "album", "chum", "ум", "эм", "_um", "um_", "um-", "(um)", "[uh]", "um.", "um,um"]
WORDS = ["hello", "world", "So", "I", "think", "we", "should", "ship", "it", "on", "Friday", "привіт", "світе",
         "Привіт", "Ёж", "ёж", "thank", "you", "Thank", "for", "watching", "bye", "The", "END", "the end",
         "subscribe", "(applause)", "[BLANK_AUDIO]", "[Music]", "(смех)", "see you", "[ foo ] bar", "(a) b (c)",
         "Продолжение следует", "Дякую", "x1", "9", "ß", "i", "new line"]
PUNCT = list(".,!?-_()[]{}:;'\"/\\@#…«»") + [".", "...", "!!", "?!", ".,"]
SPACES = [" ", " ", " ", "  ", "\t", "\n", "\r\n", "\v", "\f", "\r", " ", "   ", " ", "　",
          "\u0085", "​"]
ODD = ["K", "İ", "\x00", "\U0001f99c", "ß", "ǆ", "ẞ", "K", "k", "İ"]
ALPHABET = (string.ascii_letters + string.digits + "_.,!?()[]- \t\n\r\v\f" + "абвгдеёжзиіїйклмнопрстуфхцчшщъыьэюя"
            + "K \x00")


def random_text(rng: random.Random) -> str:
    kind = rng.random()
    if kind < 0.15:
        return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 24)))
    pools = (FILLERS, WORDS, PUNCT, SPACES, ODD)
    weights = (4, 5, 2, 4, 1)
    pieces = []
    for _ in range(rng.randint(0, 12)):
        pieces.append(rng.choices(rng.choices(pools, weights)[0])[0])
        if rng.random() < 0.55:
            pieces.append(rng.choice(SPACES))
    text = "".join(pieces)
    if rng.random() < 0.3:
        text = rng.choice(SPACES) + text + rng.choice(SPACES)
    if rng.random() < 0.15:
        text = rng.choice(["(", "[", "(("]) + text + rng.choice([")", "]", "))", ")."])
    return text


def sample(count, seed=SEED):
    rng = random.Random(seed)
    return [random_text(rng) for _ in range(count)]


def mismatches(cases, py, lua_fn):
    bad = []
    for case in cases:
        want, got = lua_fn(case), py(case)
        if want != got:
            bad.append((case, want, got))
    return bad


def explain(bad):
    return "\n".join(f"input={c!r} lua={w!r} python={g!r}" for c, w, g in bad[:8]) + f"\n{len(bad)} mismatches"


# ---------------------------------------------------------------- golden vectors (Appendix C)

POST_PROCESS_VECTORS = [
    ("Um, so I think, uh, we should ship it on Friday.", None, ", so I think, , we should ship it on Friday."),
    ("hello world", None, "Hello world"),
    ("hello world", "terminal", "hello world"),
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
]


@pytest.mark.parametrize("text,app,expected", POST_PROCESS_VECTORS)
def test_post_process_vectors_agree(lua, text, app, expected):
    lua_app = LUA_TERMINAL if app else None
    py_app = LINUX_TERMINAL if app else None
    assert lua.call("postProcess", text, lua_app) == expected
    assert tp.post_process(text, py_app) == expected


HALLUCINATION_TRUE = ["You", "Thank you.", "thank you!", "Thank you for watching", "(applause)", "[BLANK_AUDIO]",
                      "[Music]", "(смех)", "Thanks for watching!!", "you.", "Bye.", "see you.", "(a) b (c)",
                      "the end", "THE END.", "Subscribe"]
HALLUCINATION_FALSE = ["Hello", "", " ", "Продолжение следует...", "Дякую за перегляд!", "[ foo ] bar"]


@pytest.mark.parametrize("text", HALLUCINATION_TRUE + HALLUCINATION_FALSE)
def test_hallucination_vectors_agree(lua, text):
    expected = text in HALLUCINATION_TRUE
    assert lua.call("isHallucination", text) is expected
    assert tp.is_hallucination(text) is expected


# ---------------------------------------------------------------- random differential runs

def test_post_process_random(lua):
    cases = sample(N_RANDOM)
    assert len(cases) >= 2000
    bad = mismatches(cases, lambda s: tp.post_process(s), lambda s: lua.call("postProcess", s, None))
    assert not bad, explain(bad)


def test_post_process_random_in_terminal(lua):
    cases = sample(N_RANDOM, SEED + 1)
    bad = mismatches(cases, lambda s: tp.post_process(s, LINUX_TERMINAL), lambda s: lua.call("postProcess", s, LUA_TERMINAL))
    assert not bad, explain(bad)


def test_is_hallucination_random(lua):
    cases = sample(N_RANDOM, SEED + 2)
    bad = mismatches(cases, tp.is_hallucination, lambda s: lua.call("isHallucination", s))
    assert not bad, explain(bad)


def hallucination_variants():
    """Every list entry with case changes, trailing punctuation, padding and look-alike letters."""
    rng = random.Random(SEED + 3)
    out = []
    for entry in tp.HALLUCINATIONS:
        for _ in range(12):
            variant = "".join(c.upper() if rng.random() < 0.4 else c for c in entry)
            variant = variant.replace("k", "K") if rng.random() < 0.2 else variant
            variant = variant.replace("i", "İ") if rng.random() < 0.1 else variant
            variant = rng.choice(["", " ", "\n", " "]) + variant + rng.choice(["", ".", "!", "?!", "...", " ", "\t", ".\n", " "])
            out.append(variant)
        out.extend([entry, entry.upper(), entry + ".", "x " + entry, entry + " x"])
    return out


def test_is_hallucination_list_variants(lua):
    cases = hallucination_variants()
    assert len(cases) > 300
    bad = mismatches(cases, tp.is_hallucination, lambda s: lua.call("isHallucination", s))
    assert not bad, explain(bad)
    assert any(tp.is_hallucination(c) for c in cases)


def test_normalize_text_random(lua):
    cases = sample(N_RANDOM, SEED + 4)
    bad = mismatches(cases, tp.normalize_text, lambda s: lua.call("normalizeText", s))
    assert not bad, explain(bad)


def test_strip_timestamps_random(lua):
    rng = random.Random(SEED + 5)
    stamps = ["[00:00:00.000 --> 00:00:01.000]", "[BLANK_AUDIO]", "[", "]", "[]", "[[x]]", "[a\nb]", "]["]
    cases = []
    for _ in range(N_RANDOM):
        parts = [rng.choice(stamps) if rng.random() < 0.4 else random_text(rng) for _ in range(rng.randint(0, 5))]
        cases.append(rng.choice(["", " ", "\n"]).join(parts))
    bad = mismatches(cases, tp.strip_timestamps, lambda s: lua.call("stripTimestamps", s))
    assert not bad, explain(bad)


# ---------------------------------------------------------------- joinApiText


def random_segment(rng):
    kind = rng.random()
    text = random_text(rng)
    if kind < 0.55:
        return {"text": text}
    if kind < 0.65:
        return {"text": text, "start": rng.random(), "end": 1, "id": 3}
    if kind < 0.72:
        return {"notext": 1}
    if kind < 0.78:
        return {"text": rng.choice([5, 1.5, True, ["a"], {"x": 1}])}
    if kind < 0.84:
        return rng.choice(["plain", 7, False, ["x"], {}, [text]])
    return {"text": " " + text}


def random_decoded(rng):
    decoded = {}
    kind = rng.random()
    if kind < 0.6:
        decoded["segments"] = [random_segment(rng) for _ in range(rng.randint(1, 6))]
    elif kind < 0.7:
        decoded["segments"] = []
    elif kind < 0.78:
        decoded["segments"] = {"a": 1}
    elif kind < 0.85:
        decoded["segments"] = rng.choice(["str", 5, True, False])
    if rng.random() < 0.8:
        decoded["text"] = rng.choice([random_text(rng), "a\nb\r\nc", "no segments\n", "\r\n", ""])
    return decoded


def test_join_api_text_random(lua):
    rng = random.Random(SEED + 6)
    cases = [random_decoded(rng) for _ in range(N_RANDOM)]
    assert len(cases) >= 2000
    bad = []
    for decoded in cases:
        want = lua.eval("return joinApiText(" + lo.literal(decoded) + ")")
        got = tp.join_api_text(decoded)
        if want != got:
            bad.append((decoded, want, got))
    assert not bad, explain(bad)


JOIN_VECTORS = [
    ({"segments": [{"text": " Hello wor"}, {"text": "ld. How are"}, {"text": " you?"}]}, " Hello world. How are you?"),
    ({"segments": [], "text": "a\nb\r\nc"}, "abc"),
    ({"text": "no segments\n"}, "no segments"),
    ({"segments": [{"text": "x"}, {"notext": 1}, {"text": "y"}], "text": "zzz"}, "xy"),
]


@pytest.mark.parametrize("decoded,expected", JOIN_VECTORS)
def test_join_api_text_vectors_agree(lua, decoded, expected):
    assert lua.eval("return joinApiText(" + lo.literal(decoded) + ")") == expected
    assert tp.join_api_text(decoded) == expected


# ---------------------------------------------------------------- normalizeApiLang and curlErrorMessage

def test_language_table_is_the_lua_table(lua):
    table = lo.lang_table()
    assert len(table) >= 99
    assert tp._LANG_CODES == table


def test_normalize_api_lang_agrees(lua):
    rng = random.Random(SEED + 7)
    names = list(lo.lang_table())
    cases = []
    for name in names:
        cases += [name, name.upper(), name.title(), " " + name, name + " ", name.replace("a", "K")]
    cases += [random_text(rng) for _ in range(500)] + ["", "en", "xx", "kKorean", "Korean", "AUTO"]
    bad = mismatches(cases, tp.normalize_api_lang, lambda s: lua.call("normalizeApiLang", s))
    assert not bad, explain(bad)
    assert tp.normalize_api_lang(None) is None and lua.call("normalizeApiLang", None) is None


def test_curl_error_message_agrees(lua):
    rng = random.Random(SEED + 8)
    codes = [6, 7, 22, 28, 35, 0, 1, 2, 5, 18, 52, 56, 60, 99] + [rng.randint(0, 100) for _ in range(40)]
    stderrs = [None, "", " ", "boom", "boom\n", "curl: (7) Failed to connect\r\n", " lead", "a  b\t\n "]
    for code in codes:
        for err in stderrs:
            assert tp.curl_error_message(code, err) == lua.call("curlErrorMessage", code, err), (code, err)
