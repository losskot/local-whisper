"""Independent audit: random key traffic through the pure hold tracker (SPEC 4.2). Invariants: decisions
alternate (press, then one release or cancel), the tracker is never ACTIVE while the trigger is not fully held,
a press happens only on the event that completes the trigger, and a cancelled or pre-held trigger stays dead
until every trigger key is up."""

import random

import pytest

from localwhisper.hotkey import CANCEL, PRESS, RELEASE, HoldTracker, TriggerSpec

SPECS = ["rightctrl", "leftctrl+leftalt", "f9", "leftmeta+leftshift+a"]


@pytest.mark.parametrize("spec_text", SPECS)
@pytest.mark.parametrize("guard", [0, 350])
def test_random_event_streams_keep_the_invariants(spec_text, guard):
    rng = random.Random("%s/%d" % (spec_text, guard))      # deterministic across runs
    spec = TriggerSpec.parse(spec_text)
    pool = list(spec.codes) + [30, 31, 42, 29, 97, 56, 125]
    for _case in range(300):
        tracker = HoldTracker(spec, guard)
        devices = ["d1", "d2", "d3"]
        held0 = {}
        for dev in devices[:2]:
            held0[dev] = {k for k in pool if rng.random() < 0.2}
            tracker.add_device(dev, held0[dev], 0.0)
        now, expect_active, dead_until_up = 0.0, False, False
        pending = {"d1": set(held0["d1"]), "d2": set(held0["d2"])}
        dead_until_up = tracker.trigger_held()                     # held when seen: not a press
        for _step in range(rng.randint(5, 60)):
            now += rng.choice((0.0, 0.01, 0.1, 0.4))
            roll = rng.random()
            if roll < 0.07 and "d3" not in pending:
                pending["d3"] = {k for k in pool if rng.random() < 0.15}
                out = tracker.add_device("d3", pending["d3"], now)
            elif roll < 0.12 and len(pending) > 1:
                gone = rng.choice(list(pending))
                pending.pop(gone)
                out = tracker.remove_device(gone, now)
            else:
                dev = rng.choice(list(pending))
                code = rng.choice(pool)
                value = rng.choice((0, 1, 1, 0, 2))
                if value == 1:
                    pending[dev].add(code)
                elif value == 0:
                    pending[dev].discard(code)
                out = tracker.key(dev, code, value, now)
            union = set().union(*pending.values())
            full = set(spec.codes) <= union
            for decision in out:
                if decision == PRESS:
                    assert not expect_active, "second press without a release"
                    assert full, "press while the trigger is not fully held"
                    assert not dead_until_up, "press from a trigger that was held at start or cancelled"
                    expect_active = True
                else:
                    assert expect_active, "%s without a press" % decision
                    expect_active = False
                    if decision == CANCEL:
                        dead_until_up = True
            if tracker.state == tracker.ACTIVE:
                assert expect_active and full
            if expect_active:
                assert full or RELEASE in out or CANCEL in out, "ACTIVE although the trigger is not held"
            if not (set(spec.codes) & union):
                dead_until_up = False
            if dead_until_up and not expect_active:
                assert tracker.state in (tracker.BLOCKED, tracker.IDLE)
        assert tracker.trigger_held() == (set(spec.codes) <= set().union(*pending.values()))
