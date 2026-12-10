"""install.sh, uninstall.sh and the documentation of PLAN T18.

Every run of a script gets a throwaway HOME and `tests/stubs` first on PATH, where `systemctl`
and `gnome-extensions` are stubs that only append their arguments to a log file. Nothing here
talks to the real systemd user manager, GNOME Shell, VocaLinux or the real home directory.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from localwhisper import cli, config, hotkey

LINUX = Path(__file__).resolve().parents[2]
REPO = LINUX.parent
INSTALL = LINUX / "install.sh"
UNINSTALL = LINUX / "uninstall.sh"
STUBS = LINUX / "tests" / "stubs"
README = LINUX / "README.md"
CHECKLIST = LINUX / "docs" / "MORNING_CHECKLIST.md"
UNIT_TEMPLATE = LINUX / "systemd" / "local-whisper.service"
EXT_UUID = "local-whisper@local"
UNIT = "local-whisper.service"

INSTALL_CALLS = {
    "systemctl --user daemon-reload",
    f"systemctl --user enable {UNIT}",
    f"systemctl --user start {UNIT}",
    "gnome-extensions list",
    f"gnome-extensions enable {EXT_UUID}",
}
UNINSTALL_CALLS = {f"systemctl --user disable --now {UNIT}", "systemctl --user daemon-reload"}


# ------------------------------------------------------------------ helpers

@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def stub_log(tmp_path):
    return tmp_path / "stub-calls.log"


def calls(stub_log):
    return stub_log.read_text().splitlines() if stub_log.exists() else []


def run_script(script, home, *args, stub_log=None, ext_known=False, home_value=None, cwd=None):
    env = {"HOME": str(home) if home_value is None else home_value,
           "PATH": f"{STUBS}:/usr/bin:/bin", "LANG": "C.UTF-8"}
    if stub_log is not None:
        env["LW_STUB_LOG"] = str(stub_log)
    if ext_known:
        env["LW_STUB_EXT_KNOWN"] = "1"
    return subprocess.run([str(script), *args], env=env, cwd=cwd or str(LINUX), text=True,
                          capture_output=True, timeout=120)


def install(home, *args, **kw):
    return run_script(INSTALL, home, *args, **kw)


def uninstall(home, *args, **kw):
    return run_script(UNINSTALL, home, *args, **kw)


def snapshot(root):
    """Everything below `root` that a change would show up in: type, size, mtime, link target, content hash."""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        st = path.lstat()
        kind = "l" if path.is_symlink() else "d" if path.is_dir() else "f"
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if kind == "f" else ""
        target = os.readlink(path) if kind == "l" else ""
        out[str(path.relative_to(root))] = (kind, st.st_size if kind == "f" else 0, st.st_mtime_ns, target, digest)
    return out


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def rendered_unit():
    return UNIT_TEMPLATE.read_text().replace("@LINUX_DIR@", str(LINUX))


# ------------------------------------------------------------------ install.sh

def test_fresh_install_creates_the_files_the_daemon_reads(home, stub_log, monkeypatch):
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 0, done.stdout + done.stderr

    unit = home / ".config/systemd/user" / UNIT
    assert unit.read_text() == rendered_unit()
    assert "@LINUX_DIR@" not in unit.read_text()

    ext = home / ".local/share/gnome-shell/extensions" / EXT_UUID
    assert ext.is_symlink() and os.readlink(ext) == str(LINUX / "extension" / EXT_UUID)
    assert (ext / "metadata.json").is_file()

    lwctl = home / ".local/bin/lwctl"
    assert lwctl.is_symlink() and os.readlink(lwctl) == str(LINUX / "bin/lwctl") and os.access(lwctl, os.X_OK)

    lw = home / ".local-whisper"
    assert (lw / "voice-archive").is_dir() and (home / ".local/state/local-whisper").is_dir()
    assert (lw.stat().st_mode & 0o777) == 0o700
    assert (lw / "api.json").read_text() == json.dumps(config.API_DEFAULTS, indent=2) + "\n"
    assert (lw / "model").read_text().strip() == "API"

    # The files are what the daemon's settings layer reads.
    monkeypatch.setenv("LW_HOME", str(lw))
    assert config.load_api_config() == config.default_api_config()
    assert config.get_model_name() == "API" and config.is_api_mode()
    prompt = config.read_prompt()
    assert prompt and re.search("[а-яіїє]", prompt) and re.search("[a-z]", prompt)

    assert calls(stub_log) == ["systemctl --user daemon-reload"]      # --no-start: nothing else, no gnome-extensions
    assert tree(home) == sorted([
        ".config", ".config/systemd", ".config/systemd/user", f".config/systemd/user/{UNIT}",
        ".local", ".local/bin", ".local/bin/lwctl", ".local/share", ".local/share/gnome-shell",
        ".local/share/gnome-shell/extensions", f".local/share/gnome-shell/extensions/{EXT_UUID}",
        ".local/state", ".local/state/local-whisper", ".local-whisper", ".local-whisper/api.json",
        ".local-whisper/model", ".local-whisper/prompt", ".local-whisper/voice-archive"])
    assert "log out" in done.stdout and f"gnome-extensions enable {EXT_UUID}" in done.stdout   # printed, not performed


def test_second_run_changes_nothing(home, stub_log):
    assert install(home, "--no-start", stub_log=stub_log).returncode == 0
    before = snapshot(home)
    time.sleep(0.05)
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 0, done.stdout + done.stderr
    assert snapshot(home) == before
    assert "created" not in done.stdout and "updated" not in done.stdout
    assert done.stdout.count("unchanged") == 3 and done.stdout.count("kept") == 3


def test_existing_settings_are_never_overwritten(home, stub_log):
    lw = home / ".local-whisper"
    lw.mkdir()
    (lw / "api.json").write_text('{"providers": []}\n')
    (lw / "model").write_text("medium\n")
    (lw / "prompt").write_text("")
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 0
    assert (lw / "api.json").read_text() == '{"providers": []}\n'
    assert (lw / "model").read_text() == "medium\n"
    assert (lw / "prompt").read_text() == ""
    assert done.stdout.count("kept") == 3


def test_a_changed_unit_and_a_stale_link_are_repaired(home, stub_log):
    assert install(home, "--no-start", stub_log=stub_log).returncode == 0
    unit = home / ".config/systemd/user" / UNIT
    unit.write_text("[Service]\nExecStart=/bin/false\n")
    ext = home / ".local/share/gnome-shell/extensions" / EXT_UUID
    ext.unlink()
    ext.symlink_to("/nonexistent/elsewhere")
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 0
    assert unit.read_text() == rendered_unit()
    assert os.readlink(ext) == str(LINUX / "extension" / EXT_UUID)
    assert "updated" in done.stdout


def test_a_real_directory_at_the_extension_path_stops_the_install_before_any_change(home, stub_log):
    target = home / ".local/share/gnome-shell/extensions" / EXT_UUID
    target.mkdir(parents=True)
    (target / "mine.txt").write_text("keep")
    before = snapshot(home)
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 1 and "not a symlink" in done.stderr
    assert snapshot(home) == before
    assert calls(stub_log) == []


def test_a_foreign_lwctl_is_left_alone_with_a_warning(home, stub_log):
    foreign = home / ".local/bin/lwctl"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("#!/bin/sh\necho mine\n")
    done = install(home, "--no-start", stub_log=stub_log)
    assert done.returncode == 0
    assert foreign.read_text() == "#!/bin/sh\necho mine\n" and not foreign.is_symlink()
    assert "warning" in done.stderr and "lwctl" in done.stderr


@pytest.mark.parametrize("home_value", ["", "/", "relative/path", "NOSUCHDIR"])
def test_an_unusable_home_is_refused(home, stub_log, home_value):
    value = str(home / "missing") if home_value == "NOSUCHDIR" else home_value
    done = install(home, "--no-start", stub_log=stub_log, home_value=value)
    assert done.returncode == 2 and "HOME" in done.stderr
    assert calls(stub_log) == []
    assert tree(home) == []


def test_a_path_a_unit_cannot_carry_is_refused(tmp_path, home, stub_log):
    odd = tmp_path / "has space" / "linux"
    (odd / "systemd").mkdir(parents=True)
    (odd / "extension" / EXT_UUID).mkdir(parents=True)
    shutil.copy(INSTALL, odd / "install.sh")
    shutil.copy(UNIT_TEMPLATE, odd / "systemd" / UNIT)
    done = run_script(odd / "install.sh", home, "--no-start", stub_log=stub_log)
    assert done.returncode == 1 and "systemd unit cannot carry" in done.stderr
    assert tree(home) == [] and calls(stub_log) == []


def test_options(home, stub_log):
    helped = install(home, "--help", stub_log=stub_log)
    assert helped.returncode == 0 and "--no-start" in helped.stdout and "--enable" in helped.stdout
    wrong = install(home, "--bogus", stub_log=stub_log)
    assert wrong.returncode == 2 and "unknown option" in wrong.stderr
    assert tree(home) == [] and calls(stub_log) == []


def test_default_mode_enables_the_extension_only_when_the_shell_lists_it(home, stub_log):
    unknown = install(home, stub_log=stub_log)
    assert unknown.returncode == 0
    assert calls(stub_log) == ["systemctl --user daemon-reload", "gnome-extensions list"]
    assert "does not know" in unknown.stdout

    stub_log.unlink()
    known = install(home, stub_log=stub_log, ext_known=True)
    assert known.returncode == 0
    assert calls(stub_log) == ["systemctl --user daemon-reload", "gnome-extensions list",
                               f"gnome-extensions enable {EXT_UUID}"]
    assert f"enabled    extension {EXT_UUID}" in known.stdout


def test_enable_flag_enables_and_starts_the_unit_and_no_start_withholds_the_start(home, stub_log):
    done = install(home, "--enable", stub_log=stub_log)
    assert done.returncode == 0
    assert calls(stub_log) == ["systemctl --user daemon-reload", f"systemctl --user enable {UNIT}",
                               f"systemctl --user start {UNIT}", "gnome-extensions list"]
    stub_log.unlink()
    held = install(home, "--enable", "--no-start", stub_log=stub_log)
    assert held.returncode == 0
    assert calls(stub_log) == ["systemctl --user daemon-reload", f"systemctl --user enable {UNIT}"]


def test_the_unit_is_never_enabled_or_started_by_default(home, stub_log):
    install(home, stub_log=stub_log, ext_known=True)
    install(home, "--no-start", stub_log=stub_log)
    assert not [c for c in calls(stub_log) if " enable " in c and c.startswith("systemctl")]
    assert not [c for c in calls(stub_log) if " start " in c and c.startswith("systemctl")]


@pytest.mark.parametrize("args", [(), ("--no-start",), ("--enable",), ("--enable", "--no-start")])
def test_install_makes_no_call_beyond_its_own_unit_and_extension(home, stub_log, args):
    autostart = home / ".config/autostart/vocalinux.desktop"
    autostart.parent.mkdir(parents=True)
    autostart.write_text("[Desktop Entry]\nName=Vocalinux\nX-GNOME-Autostart-enabled=true\n")
    before = snapshot(home / ".config/autostart")
    done = install(home, *args, stub_log=stub_log, ext_known=True)
    assert done.returncode == 0
    assert set(calls(stub_log)) <= INSTALL_CALLS
    assert "vocalinux" not in " ".join(calls(stub_log)).lower()
    assert snapshot(home / ".config/autostart") == before
    assert "VocaLinux is present" in done.stdout


# ------------------------------------------------------------------ uninstall.sh

def test_uninstall_reverses_the_install_and_keeps_the_settings(home, stub_log):
    install(home, "--no-start", stub_log=stub_log)
    (home / ".local-whisper/recent.json").write_text("[]")
    stub_log.unlink()
    done = uninstall(home, stub_log=stub_log)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (home / ".config/systemd/user" / UNIT).exists()
    assert not (home / ".local/share/gnome-shell/extensions" / EXT_UUID).is_symlink()
    assert not (home / ".local/bin/lwctl").is_symlink()
    for name in ("api.json", "model", "prompt", "recent.json"):
        assert (home / ".local-whisper" / name).is_file()
    assert (home / ".local-whisper/voice-archive").is_dir()
    assert calls(stub_log) == [f"systemctl --user disable --now {UNIT}", "systemctl --user daemon-reload"]
    assert "Kept" in done.stdout and "VocaLinux was not touched" in done.stdout
    assert f"gnome-extensions disable {EXT_UUID}" in done.stdout          # printed, not run


def test_uninstall_twice_and_on_a_clean_home_is_quiet_and_calls_nothing(home, stub_log):
    assert uninstall(home, stub_log=stub_log).returncode == 0
    install(home, "--no-start", stub_log=stub_log)
    uninstall(home, stub_log=stub_log)
    stub_log.unlink()
    again = uninstall(home, stub_log=stub_log)
    assert again.returncode == 0 and calls(stub_log) == []
    assert tree(home / ".local-whisper") == ["api.json", "model", "prompt", "voice-archive"]


def test_uninstall_leaves_what_it_did_not_create(home, stub_log):
    unit = home / ".config/systemd/user" / UNIT
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\nExecStart=/usr/bin/true\n")
    ext = home / ".local/share/gnome-shell/extensions" / EXT_UUID
    ext.parent.mkdir(parents=True)
    ext.symlink_to("/somewhere/else/other-extension")
    lwctl = home / ".local/bin/lwctl"
    lwctl.parent.mkdir(parents=True)
    lwctl.write_text("#!/bin/sh\n")
    before = snapshot(home)
    done = uninstall(home, stub_log=stub_log)
    assert done.returncode == 0
    assert snapshot(home) == before
    assert calls(stub_log) == []
    assert done.stderr.count("left alone") == 3


def test_uninstall_leaves_a_real_extension_directory(home, stub_log):
    ext = home / ".local/share/gnome-shell/extensions" / EXT_UUID
    ext.mkdir(parents=True)
    (ext / "extension.js").write_text("// mine\n")
    done = uninstall(home, stub_log=stub_log)
    assert done.returncode == 0 and (ext / "extension.js").read_text() == "// mine\n"


def test_uninstall_never_touches_vocalinux(home, stub_log):
    install(home, "--no-start", stub_log=stub_log)
    autostart = home / ".config/autostart/vocalinux.desktop"
    autostart.parent.mkdir(parents=True)
    autostart.write_text("[Desktop Entry]\nName=Vocalinux\n")
    before = snapshot(home / ".config/autostart")
    stub_log.unlink()
    uninstall(home, stub_log=stub_log)
    assert snapshot(home / ".config/autostart") == before
    assert set(calls(stub_log)) <= UNINSTALL_CALLS
    assert "vocalinux" not in " ".join(calls(stub_log)).lower()


# ------------------------------------------------------------------ static guards on the scripts

def executable_text(path):
    """The script without comments, here-documents and the strings that only print advice."""
    lines, closer = [], None
    for line in Path(path).read_text().splitlines():
        if closer is not None:
            if line.strip() == closer:
                closer = None
            continue
        match = re.search(r"<<-?\s*'?\"?(\w+)'?\"?\s*$", line)
        if match:
            closer = match.group(1)
            line = line[:match.start()]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r'(say|warn|die)\b', stripped) or re.search(r'\b(say|warn|die) "', stripped):
            line = re.sub(r'\b(say|warn|die) ".*?"', r"\1 STR", line)
        lines.append(line)
    return "\n".join(lines)


@pytest.mark.parametrize("script", [INSTALL, UNINSTALL], ids=lambda p: p.name)
def test_scripts_are_strict_and_never_use_the_forbidden_commands(script):
    text = script.read_text()
    assert text.startswith("#!/usr/bin/env bash\n") and "\nset -euo pipefail\n" in text
    assert os.access(script, os.X_OK)
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
    body = executable_text(script)
    forbidden = r"\b(sudo|pkill|killall|kill|gsettings|dconf|busctl|gdbus|dbus-send|loginctl)\b"
    for line in body.splitlines():
        assert not re.search(forbidden, line), f"{script.name}: {line}"
        assert "vocalinux" not in line.lower() or "pgrep" in line or "autostart" in line, line
        assert "rm -rf" not in line, line
    for verb in re.findall(r"systemctl --user ([a-z-]+)", body):
        assert verb in {"daemon-reload", "enable", "start", "disable"}, f"{script.name}: systemctl --user {verb}"
    ext_verbs = re.findall(r"gnome-extensions ([a-z]+)", body)
    if script == UNINSTALL:
        assert ext_verbs == []
    else:
        assert set(ext_verbs) <= {"list", "enable"}


def test_shellcheck_is_clean_when_it_is_installed():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    done = subprocess.run([shellcheck, "-x", str(INSTALL), str(UNINSTALL), str(STUBS / "systemctl"),
                           str(STUBS / "gnome-extensions")], capture_output=True, text=True)
    assert done.returncode == 0, done.stdout


def test_the_stubs_only_log(tmp_path):
    fakes = tmp_path / "fakes"                       # a command in the temp directory is a test fake for the guard
    shutil.copytree(STUBS, fakes)
    log = tmp_path / "log"
    env = {"PATH": "/usr/bin:/bin", "LW_STUB_LOG": str(log)}
    for argv in (["systemctl", "--user", "stop", "anything"], ["gnome-extensions", "enable", "x"]):
        assert subprocess.run([str(fakes / argv[0]), *argv[1:]], env=env).returncode == 0
    assert log.read_text().splitlines() == ["systemctl --user stop anything", "gnome-extensions enable x"]
    assert subprocess.run([str(fakes / "systemctl"), "--user", "is-active", "x"], env=env,
                          capture_output=True, text=True).stdout.strip() == "inactive"


# ------------------------------------------------------------------ documentation

def section(text, heading):
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    assert match, f"no section {heading!r}"
    return match.group(1)


def sources():
    files = sorted((LINUX / "localwhisper").glob("*.py")) + sorted((LINUX / "ui_gtk3").glob("*.py"))
    return "\n".join(f.read_text() for f in files)


def test_the_documents_exist_without_placeholders():
    for doc in (README, CHECKLIST):
        text = doc.read_text()
        assert len(text) > 2000
        assert not re.search(r"\b(TODO|TBD|FIXME|XXX)\b", text), doc.name


def test_the_readme_has_the_sections_the_owner_needs():
    text = README.read_text()
    for heading in ("Requirements", "What was verified on this machine", "Install", "Trigger key", "Settings files",
                    "Providers", "Voice commands", "Extension and fallback UI", "Known limits", "Troubleshooting"):
        assert re.search(rf"^## {re.escape(heading)}$", text, re.M), heading
    providers = section(text, "Providers")
    assert "8002" in providers and "8003" in providers and "records every request" in providers
    assert "GNOME Shell 50.1" in text and "Wayland" in text


def test_every_troubleshooting_line_is_a_real_log_line():
    rows = re.findall(r"^\| `([^`]+)` \|", section(README.read_text(), "Troubleshooting"), re.M)
    assert len(rows) >= 15
    code = sources()
    for cell in rows:
        for piece in cell.split("..."):
            if piece.strip():
                assert piece.strip() in code, f"README names a log line that no source has: {cell!r} ({piece!r})"


def test_every_setting_file_in_the_readme_is_one_the_code_reads():
    cells = re.findall(r"^\| (`[^|]+?) \|", section(README.read_text(), "Settings files"), re.M)
    names = {n.rstrip("/") for cell in cells for n in re.findall(r"`([^`]+)`", cell)}
    assert {"lang", "model", "output", "enter", "mic", "prompt", "trigger", "api.json", "azure.json", "recent.json",
            "focus_check", "sounds", "paste_rules", "no_capitalize", "hallucinations.txt", "actions.py",
            "voice-archive"} <= names
    code = sources()
    for name in names:
        assert re.search(rf"""["'`/ ]{re.escape(name)}["'`\s:.,]""", code), f"no code reads {name!r}"
    for name in ("wake", "wake-model"):
        assert name in names


def test_the_readme_and_checklist_name_only_real_lwctl_commands():
    parser = cli.build_parser()
    real = set(next(a for a in parser._actions if a.choices).choices)
    for doc in (README, CHECKLIST):
        used = set(re.findall(r"^\s*(?:\S+=\S+ )*lwctl (\S+)", doc.read_text(), re.M))
        assert used and used <= real, (doc.name, used - real)
    assert {"status", "ping", "get", "set", "cycle", "emergency-stop", "last-insert", "feed"} <= real


def test_trigger_names_in_the_readme_are_the_ones_the_hotkey_module_accepts():
    section_text = section(README.read_text(), "Trigger key")
    for name in hotkey.MODIFIERS:
        assert name in section_text
    for spec in ("leftalt", "rightalt", "rightctrl", "rightmeta", "leftctrl+leftalt"):
        hotkey.TriggerSpec.parse(spec)
    assert hotkey.DEFAULT_TRIGGER == "rightctrl" and "`rightctrl`" in section_text


def test_the_readme_api_json_example_is_the_default_file():
    block = re.search(r"```json\n(.*?)```", section(README.read_text(), "Providers"), re.S).group(1)
    assert json.loads(block) == config.API_DEFAULTS


def test_options_are_documented_where_the_script_prints_them(home):
    usage = install(home, "--help").stdout
    readme_install = section(README.read_text(), "Install")
    for option in ("--no-start", "--enable"):
        assert option in usage and option in readme_install
    assert "--enable" in CHECKLIST.read_text()


def test_paths_the_documents_name_exist():
    text = README.read_text()
    for relative in ("docs/SPEC.md", "docs/ARCHITECTURE.md", "docs/MORNING_CHECKLIST.md", "bin/lwctl",
                     f"extension/{EXT_UUID}", "ui_gtk3", "localwhisper/data/actions.example.py"):
        assert relative in text and (LINUX / relative).exists(), relative
    assert json.loads((LINUX / "extension" / EXT_UUID / "metadata.json").read_text())["uuid"] == EXT_UUID
    checklist = CHECKLIST.read_text()
    assert EXT_UUID in checklist and "app-gnome-vocalinux-*.scope" in checklist


@pytest.mark.parametrize("relative", ["hammerspoon/init.lua", "docs/VOICE_COMMANDS.md"])
def test_repository_files_outside_linux_that_the_readme_names_exist(relative):
    """`linux/` is meant to be usable on its own: without the repository root around it (a `git archive HEAD linux`)
    these two files are missing, and the test says which instead of failing."""
    if not (REPO / relative).is_file():
        pytest.skip(f"{REPO / relative} is not in this checkout: only linux/ is present, the files of the "
                    "repository root are not")
    assert relative in README.read_text()
