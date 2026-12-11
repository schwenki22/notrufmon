"""The probe's test cycles stay on the site's slot (offset within the interval)."""
import asyncio

import pytest

from notrufmon.probe import agent
from notrufmon.probe.agent import Probe, next_slot_wait


def test_next_slot_wait():
    assert next_slot_wait(450, 900, 900 * 1000) == 450             # on the full interval -> half an interval
    assert next_slot_wait(450, 900, 900 * 1000 + 450) == 0         # exactly on the slot
    assert next_slot_wait(450, 900, 900 * 1000 + 451) == 899        # just missed -> next interval


class Stop(Exception):
    pass


def test_manual_run_does_not_shift_the_schedule(tmp_path, monkeypatch):
    """A manual test run (web UI) at an arbitrary time used to move all later cycles to that time."""
    p = Probe({"server_url": "http://127.0.0.1:1", "token": "t", "state_dir": str(tmp_path)})
    p.cfg = {"schedule": {"interval_s": 900, "gap_s": 5, "call_s": 15, "offset_s": 450},
             "lines": [{"id": 1, "label": "A"}, {"id": 2, "label": "B"}]}
    p.uas = {1: None, 2: None}
    clock = [900 * 1000 + 10.0]
    starts, waits = [], []
    monkeypatch.setattr(agent.time, "time", lambda: clock[0])

    async def fake_wait(seconds):
        waits.append(seconds)
        if len(waits) == 1:                   # manual run requested 113 s after the start
            clock[0] += 113
            return True
        if len(waits) == 4:
            raise Stop
        clock[0] += seconds
        return False

    async def fake_test(line, ua, call_s):
        if line["id"] == 1:
            starts.append(clock[0] % 900)
        clock[0] += 23                         # call + set-up

    async def fake_sleep(seconds):
        clock[0] += seconds

    p._wait, p.run_test = fake_wait, fake_test
    monkeypatch.setattr(agent.asyncio, "sleep", fake_sleep)
    with pytest.raises(Stop):
        asyncio.run(p.cycles())
    assert starts[0] == 123                    # the manual run itself
    assert starts[1:] == [450, 450]            # afterwards back on the slot
