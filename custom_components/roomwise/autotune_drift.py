"""
Spot a receiver that seems to have been moved. Pure Python, no Home Assistant imports.

Fixed devices do not move, so when one receiver suddenly hears most of them
much louder or quieter than it used to, the receiver is what changed.
"""

from __future__ import annotations

from statistics import median

# A receiver is flagged when the median change over its fixed devices is at
# least this much. Measured on real recordings: receivers left alone changed by
# up to about 6 dB over weeks, and swapping receivers in far-apart rooms changed
# them by 11 dB or more. Nearby spots hear much the same, so a short move is not seen.
MOVED_DB = 10.0
MOVED_MIN_DEVICES = 3  # fewer devices to compare than this and we say nothing
NOT_HEARD_DBM = -100.0  # about the weakest signal a receiver can hear


def moved_receivers(before: dict[str, dict[str, float]], now: dict[str, dict[str, float]]) -> tuple[set[str], set[str]]:
    """
    Compare receivers with how they used to hear the same fixed devices.

    before is receiver -> device -> median rssi, now is device -> receiver ->
    median rssi (as in TuneReport). Returns (moved, compared). A device the
    receiver no longer hears counts as NOT_HEARD_DBM, but only while another
    receiver still hears it: otherwise the device is simply switched off.
    """
    moved: set[str] = set()
    compared: set[str] = set()
    for receiver, readings in before.items():
        changes = [
            abs(now[device].get(receiver, NOT_HEARD_DBM) - rssi)
            for device, rssi in readings.items()
            if any(other != receiver for other in now.get(device, {}))
        ]
        if len(changes) < MOVED_MIN_DEVICES:
            continue
        compared.add(receiver)
        if median(changes) >= MOVED_DB:
            moved.add(receiver)
    return moved, compared
