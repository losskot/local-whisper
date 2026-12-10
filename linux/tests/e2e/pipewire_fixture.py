"""Virtual microphone for the recorder tests (ARCHITECTURE 8.3 and 9.4).

The desktop belongs to its owner, so everything here is built to leave no trace and to be
silent:

* The microphone is a null-audio-sink node of class `Audio/Source/Virtual` with a unique
  name (`lw_test_<random>`). It is created by an interactive `pw-cli` that this module owns;
  without `object.linger` PipeWire destroys the node when that client dies, so even a killed
  test run cannot leave it behind (the child also gets SIGTERM when its parent dies).
* Playback is `pw-play` with `node.autoconnect=false` and `--target 0`: the stream is
  created unlinked, so nothing can be heard. It is then linked by hand to the virtual node
  and to nothing else. `pw-play --target <virtual node>` must never be used: that target is
  not valid for a Virtual source and the stream would silently fall back to the default
  sink. Links are inspected before the manual link and every 50 ms during playback; a link
  to any other node stops the player and fails the test.
* Defaults and volumes are snapshotted at the start and compared at the end. Nothing here
  calls `wpctl set-*`, `pw-metadata`, `pactl` or sets a volume.
* Every process started through `spawn()` runs in its own session. At the end the module
  reports any survivor of those process groups and kills it.
"""

import ctypes
import json
import os
import re
import secrets
import signal
import subprocess
import tempfile
import time

CREATE_NODE = ('create-node adapter { factory.name=support.null-audio-sink node.name=%(name)s '
               'node.description="LW test virtual mic" media.class=Audio/Source/Virtual '
               'audio.position=[FL FR] }\n')
_SINK_SOURCE = ("Audio/Sink", "Audio/Source")


class PipewireError(Exception):
    pass


def _tool(argv, timeout=10):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise PipewireError("%s is not installed" % argv[0])
    except subprocess.TimeoutExpired:
        raise PipewireError("%s timed out" % " ".join(argv))
    return done


def pw_dump():
    done = _tool(["pw-dump"])
    if done.returncode != 0:
        raise PipewireError("pw-dump failed (no PipeWire?): %s" % done.stderr.strip())
    return json.loads(done.stdout)


def _kind(obj):
    return obj["type"].rsplit(":", 1)[-1]


def find_node(objs, name):
    for obj in objs:
        if _kind(obj) == "Node" and obj["info"]["props"].get("node.name") == name:
            return obj
    return None


def node_ports(objs, node_id):
    """{(direction, channel): port id} of a node; direction is "input" or "output"."""
    found = {}
    for obj in objs:
        if _kind(obj) == "Port" and obj["info"]["props"].get("node.id") == node_id:
            props = obj["info"]["props"]
            found[(obj["info"]["direction"], props.get("audio.channel") or props.get("port.name"))] = obj["id"]
    return found


def node_links(objs, node_id):
    """Links that touch the node, as (output node id, input node id) pairs."""
    pairs = []
    for obj in objs:
        if _kind(obj) == "Link":
            info = obj["info"]
            if node_id in (info.get("output-node-id"), info.get("input-node-id")):
                pairs.append((info.get("output-node-id"), info.get("input-node-id")))
    return pairs


def audio_state():
    """Defaults and volumes of the audio devices, for the before/after comparison."""
    objs = pw_dump()
    state = {"defaults": objs_default(objs), "nodes": {}, "routes": {}, "wpctl": {}}
    for obj in objs:
        kind = _kind(obj)
        if kind == "Node":
            props = obj["info"]["props"]
            if props.get("media.class") in _SINK_SOURCE:
                for param in obj["info"].get("params", {}).get("Props", []):
                    if "volume" in param:
                        state["nodes"][props["node.name"]] = {
                            k: param.get(k) for k in ("volume", "mute", "channelVolumes", "softVolumes", "softMute")}
                        break
        elif kind == "Device":
            routes = []
            for route in obj["info"].get("params", {}).get("Route", []):
                routes.append({"index": route.get("index"), "direction": route.get("direction"),
                               "props": {k: v for k, v in (route.get("props") or {}).items()
                                         if k in ("volume", "mute", "channelVolumes")}})
            state["routes"][obj["info"]["props"].get("device.name", str(obj["id"]))] = routes
    for target in ("@DEFAULT_AUDIO_SINK@", "@DEFAULT_AUDIO_SOURCE@"):
        done = _tool(["wpctl", "get-volume", target])
        state["wpctl"][target] = done.stdout.strip() or done.stderr.strip()
    state["wpctl"]["status"] = _status_devices()
    return state


def _status_devices():
    """The Sinks and Sources lines of `wpctl status` (default marker `*`, volume), nothing else."""
    done = _tool(["wpctl", "status"])
    lines, inside = [], False
    for raw in done.stdout.splitlines():
        text = re.sub(r"^[\s│├└─]+", "", raw)
        if text in ("Sinks:", "Sources:"):
            inside = True
        elif text.endswith(":") and not text[:1].isdigit() and not text.startswith("*"):
            inside = False
        elif inside and raw.strip(" │"):
            lines.append(re.sub(r"\s+", " ", raw.strip(" │")))
    return lines


def _die_with_parent():
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except OSError:
        pass


def group_members(pgid):
    """Live (non-zombie) processes of a process group."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            if os.getpgid(int(name)) != pgid:
                continue
            with open("/proc/%s/stat" % name) as f:
                if f.read().rsplit(")", 1)[1].split()[0] != "Z":
                    found.append(int(name))
        except (OSError, IndexError):
            continue
    return found


class PlayResult:
    def __init__(self, play_node, peers, polls):
        self.play_node = play_node
        self.peers = peers      # ids of every node the stream was ever linked to
        self.polls = polls      # how often the links were inspected during playback


class PipewireLab:
    """Create with `PipewireLab()`, call `start()`, and finish with `close()`, which returns
    a list of problems (empty when the machine is exactly as it was found)."""

    def __init__(self):
        token = secrets.token_hex(4)
        self.mic_name = "lw_test_" + token
        self.play_name = "lw_play_" + token
        self.node_id = None
        self.before = None
        self._cli = None
        self._cli_log = None
        self._groups = []

    # ---- life cycle
    def start(self):
        self.before = audio_state()
        self._cli_log = tempfile.TemporaryFile()
        self._cli = subprocess.Popen(["pw-cli"], stdin=subprocess.PIPE, stdout=self._cli_log,
                                     stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                     preexec_fn=_die_with_parent)
        self._cli.stdin.write(CREATE_NODE % {"name": self.mic_name})
        self._cli.stdin.flush()
        objs = self._wait(lambda o: find_node(o, self.mic_name) and
                          len([k for k in node_ports(o, find_node(o, self.mic_name)["id"]) if k[0] == "input"]) >= 2,
                          5, "the virtual microphone to appear")
        self.node_id = find_node(objs, self.mic_name)["id"]
        for key, value in objs_default(objs).items():
            if isinstance(value, dict) and value.get("name") == self.mic_name:
                raise PipewireError("the virtual microphone became the %s" % key)
        return self

    def close(self):
        problems = []
        for pgid in self._groups:
            survivors = group_members(pgid)
            if survivors:
                problems.append("processes of group %d survived the test: %s" % (pgid, survivors))
            self._kill_group(pgid)
        if self._cli is not None:
            problems += self._destroy_node()
        if self.before is not None:
            after = audio_state()
            if after != self.before:
                problems.append("audio state changed: %s" % _diff(self.before, after))
        return problems

    # ---- processes
    def spawn(self, argv, **kwargs):
        """Popen in a session of its own; the group is checked and killed in close()."""
        kwargs.setdefault("start_new_session", True)
        proc = subprocess.Popen(argv, **kwargs)
        self._groups.append(proc.pid)
        return proc

    def track_group(self, pgid):
        self._groups.append(pgid)

    # ---- playback
    def play(self, wav, timeout=60):
        """Play `wav` into the virtual microphone only; see the module docstring."""
        player = self.spawn(["pw-play", "--target", "0", "-P",
                             "{ node.autoconnect=false node.dont-fallback=true node.name=%s }" % self.play_name,
                             str(wav)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        peers, polls = set(), 0
        try:
            objs = self._wait(lambda o: (find_node(o, self.play_name) and
                                         any(k[0] == "output" for k in node_ports(o, find_node(o, self.play_name)["id"]))),
                              5, "the player stream to appear", abort=player)
            play_node = find_node(objs, self.play_name)["id"]
            self._assert_only_peer(objs, play_node, allowed=set())   # nothing may be linked yet
            mine = node_ports(objs, play_node)
            mic = node_ports(objs, self.node_id)
            for (direction, channel), port in sorted(mine.items()):
                if direction != "output":
                    continue
                targets = ["FL", "FR"] if channel == "MONO" else [channel]
                for target in targets:
                    done = _tool(["pw-link", str(port), str(mic[("input", target)])])
                    if done.returncode != 0:
                        raise PipewireError("pw-link failed: %s" % done.stderr.strip())
            deadline = time.monotonic() + timeout
            while player.poll() is None:
                if time.monotonic() > deadline:
                    raise PipewireError("playback did not finish in %s s" % timeout)
                self._assert_only_peer(pw_dump(), play_node, allowed={self.node_id}, peers=peers)
                polls += 1
                time.sleep(0.05)
            if player.returncode != 0:
                raise PipewireError("pw-play exited with %s" % player.returncode)
        except BaseException:
            self._kill_group(player.pid)
            raise
        return PlayResult(play_node, peers, polls)

    def _assert_only_peer(self, objs, play_node, allowed, peers=None):
        for out_node, in_node in node_links(objs, play_node):
            other = in_node if out_node == play_node else out_node
            if peers is not None:
                peers.add(other)
            if other not in allowed:
                raise PipewireError("the test stream is linked to node %s, not to the virtual microphone "
                                    "(it would be audible)" % other)

    # ---- helpers
    def _wait(self, predicate, timeout, what, abort=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            objs = pw_dump()
            if predicate(objs):
                return objs
            if abort is not None and abort.poll() is not None:
                raise PipewireError("the process ended while waiting for %s" % what)
            time.sleep(0.03)
        extra = ""
        if self._cli_log is not None:
            self._cli_log.seek(0)
            extra = " (pw-cli said: %s)" % self._cli_log.read().decode("utf-8", "replace").strip()[-300:]
        raise PipewireError("timed out waiting for %s%s" % (what, extra))

    @staticmethod
    def _kill_group(pgid):
        for sig, grace in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)):
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                return
            end = time.monotonic() + grace
            while time.monotonic() < end:
                if not group_members(pgid):
                    return
                time.sleep(0.02)

    def _destroy_node(self):
        problems = []
        try:
            self._cli.stdin.close()
        except OSError:
            pass
        self._kill_group(self._cli.pid)       # the node dies with its owner
        self._cli.wait()
        if self._cli_log is not None:
            self._cli_log.close()
        for _ in range(100):
            if not find_node(pw_dump(), self.mic_name):
                break
            time.sleep(0.03)
        else:
            _tool(["pw-cli", "destroy", str(self.node_id)])
            time.sleep(0.3)
            problems.append("the virtual microphone outlived its owner and had to be destroyed by id")
        objs = pw_dump()
        if find_node(objs, self.mic_name) or find_node(objs, self.play_name):
            problems.append("test nodes remain after teardown")
        return problems


def objs_default(objs):
    found = {}
    for obj in objs:
        if _kind(obj) == "Metadata" and obj.get("props", {}).get("metadata.name") == "default":
            for entry in obj.get("metadata", []):
                if entry["key"].startswith("default."):
                    found[entry["key"]] = entry["value"]
    return found


def _diff(before, after):
    changes = []
    for section in before:
        if before[section] != after.get(section):
            changes.append("%s: %r -> %r" % (section, before[section], after.get(section)))
    return "; ".join(changes)
