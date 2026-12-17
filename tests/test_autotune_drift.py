"""Spotting a receiver that was moved, from how it hears devices that never move."""

from __future__ import annotations

from custom_components.roomwise.autotune_drift import moved_receivers

BEFORE = {
    "a": {"d1": -60.0, "d2": -65.0, "d3": -70.0, "d4": -90.0},
    "b": {"d1": -80.0, "d2": -75.0, "d3": -70.0, "d4": -60.0},
}


def _now(a, b):
    out = {}
    for receiver, readings in (("a", a), ("b", b)):
        for number, rssi in enumerate(readings, 1):
            if rssi is not None:
                out.setdefault(f"d{number}", {})[receiver] = rssi
    return out


def test_normal_day_to_day_changes_are_not_a_move():
    assert moved_receivers(BEFORE, _now((-66, -60, -76, -84), (-78, -75, -73, -60))) == (set(), {"a", "b"})


def test_a_moved_receiver_is_found_and_the_other_is_not():
    assert moved_receivers(BEFORE, _now((-85, -80, -60, -62), (-80, -75, -70, -60))) == ({"a"}, {"a", "b"})


def test_the_limit_itself_counts():
    assert moved_receivers(BEFORE, _now((-70, -75, -80, -100), (-80, -75, -70, -60)))[0] == {"a"}
    assert moved_receivers(BEFORE, _now((-69, -74, -79, -99), (-80, -75, -70, -60)))[0] == set()


def test_devices_it_no_longer_hears_count_when_another_receiver_hears_them():
    assert moved_receivers(BEFORE, _now((None, None, None, None), (-80, -75, -70, -60)))[0] == {"a"}


def test_devices_nobody_hears_say_nothing():
    """Two lamps are unplugged: only two devices are left to compare, too few to judge."""
    now = _now((None, None, -70, -90), (None, None, -70, -60))
    assert moved_receivers(BEFORE, now) == (set(), set())
    assert moved_receivers(BEFORE, {**now, "d1": {}, "d2": {}}) == (set(), set())


def test_devices_only_the_moved_receiver_hears_count_too():
    assert moved_receivers({"a": BEFORE["a"]}, {f"d{n}": {"a": -40.0} for n in range(1, 4)}) == ({"a"}, {"a"})


def test_one_moved_device_does_not_blame_the_receivers():
    assert moved_receivers(BEFORE, _now((-90, -65, -70, -90), (-50, -75, -70, -60)))[0] == set()
