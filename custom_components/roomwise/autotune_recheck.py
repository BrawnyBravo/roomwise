"""
Weekly background re-check of auto-tune (opt-in, off by default).

Once a week it listens like "Auto-tune rooms" does and compares. It never
changes a setting by itself: a better tuning is offered in a repair and saved
only when the user submits it. Receivers that seem to have been moved get a
repair too, and no tuning is offered until that is settled, because tuning a
receiver to a room it is no longer in makes things worse.

What it remembers (Home Assistant storage, so a restart loses nothing):
next_check, proposal, baseline (how each receiver hears the fixed devices),
suspects (receivers that looked moved last time) and moved (the ones reported).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.core import callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .autotune import DEFAULT_MIN_LANDMARKS, Landmark
from .autotune_drift import MOVED_MIN_DEVICES, moved_receivers
from .autotune_ha import (
    CONF_AUTOTUNE_LANDMARKS,
    DEFAULT_AUTOTUNE_MINUTES,
    MAX_AUTOTUNE_LANDMARKS,
    async_run_autotune,
    discover,
    result_table,
    settings_to_options,
)
from .const import (
    _LOGGER,
    CONF_ATTENUATION,
    CONF_DEVICES,
    CONF_MAX_RADIUS,
    CONF_REF_POWER,
    CONF_RSSI_OFFSETS,
    CONF_SCANNER_MAX_RADIUS,
    DOMAIN,
    REPAIR_AUTOTUNE_PROPOSAL,
    REPAIR_RECEIVER_MOVED,
)

if TYPE_CHECKING:
    import asyncio

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .autotune import TuneReport
    from .autotune_ha import Discovery
    from .coordinator import BermudaDataUpdateCoordinator

CONF_AUTOTUNE_RECHECK = "autotune_recheck"

# How often we look whether a check is due. The first look is this long after a
# start, when receivers are back and one that is not is already reported quiet
# (SCANNER_SILENT_AFTER, 30 minutes).
LOOK_INTERVAL = timedelta(hours=1)
CHECK_EVERY = 7 * 24 * 3600  # seconds
CONFIRM_AFTER = 24 * 3600  # a receiver that looks moved is checked again before we say so
PROPOSAL_MAX_AGE = 14 * 24 * 3600

# Saved by tuning, so a change means the user has tuned again since.
TUNED_KEYS = (CONF_RSSI_OFFSETS, CONF_SCANNER_MAX_RADIUS)
# Everything a proposal depends on.
BASIS_KEYS = (*TUNED_KEYS, CONF_REF_POWER, CONF_ATTENUATION, CONF_MAX_RADIUS, CONF_AUTOTUNE_LANDMARKS)

STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.autotune_recheck"


def recheck_landmarks(
    hass: HomeAssistant, coordinator: BermudaDataUpdateCoordinator, options: dict
) -> tuple[list[Landmark], Discovery]:
    """
    Find the fixed devices an unattended check may use.

    The ones the user confirmed in "Auto-tune rooms"; before that, the ones
    whose room Home Assistant knows, without those matched by a guess.
    """
    found = discover(hass, coordinator)
    saved = options.get(CONF_AUTOTUNE_LANDMARKS) or {}
    if not saved:
        return [lm for lm in found.landmarks if lm.id not in found.how][:MAX_AUTOTUNE_LANDMARKS], found
    areareg = ar.async_get(hass)
    tracked = {a.lower() for a in options.get(CONF_DEVICES, [])}
    landmarks = []
    for address, area_id in saved.items():
        area = areareg.async_get_area(area_id)
        if area is None or address.lower() in tracked:
            continue  # the room was deleted, or the device turned out to move
        device = coordinator.devices.get(address.lower())
        name = found.landmark_names.get(address.lower()) or (device.name if device is not None else address.upper())
        landmarks.append(Landmark(address.lower(), area_id, name))
        found.area_names[area_id] = area.name
    return landmarks[:MAX_AUTOTUNE_LANDMARKS], found


async def async_forget_recheck(hass: HomeAssistant) -> None:
    """Remove the repairs and everything remembered (switched off, or Roomwise removed)."""
    ir.async_delete_issue(hass, DOMAIN, REPAIR_AUTOTUNE_PROPOSAL)
    ir.async_delete_issue(hass, DOMAIN, REPAIR_RECEIVER_MOVED)
    await Store(hass, STORAGE_VERSION, STORAGE_KEY).async_remove()


class AutotuneRecheck:
    """Runs the weekly check and holds what it found until the user decides."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator: BermudaDataUpdateCoordinator) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._state: dict[str, Any] = {}
        self._task: asyncio.Task | None = None

    async def async_start(self) -> None:
        """Load what was found before, show it again if it still applies, and start looking."""
        self._state = await self._store.async_load() or {}
        # Any change of options reloads Roomwise, so this is where outdated results go.
        if self._state.get("tuned") != self._options(TUNED_KEYS):
            self._state["tuned"] = self._options(TUNED_KEYS)
            for key in ("baseline", "suspects", "moved"):
                self._state.pop(key, None)
        if not self._proposal_applies():
            self._state.pop("proposal", None)
        self._show_repairs()
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._look, LOOK_INTERVAL))

    def _options(self, keys: tuple[str, ...]) -> dict[str, Any]:
        return {key: self.entry.options.get(key) for key in keys}

    @callback
    def _look(self, _now: datetime | None = None) -> None:
        """Start a check when one is due. The time is saved, so restarts do not put it off."""
        wait = self._state.get("next_check", 0) - dt_util.utcnow().timestamp()
        if 0 < wait <= CHECK_EVERY:  # longer than a week means the clock was wrong when it was saved
            return
        if self._task is not None and not self._task.done():
            return
        # Cancelled by Home Assistant when the entry unloads.
        self._task = self.entry.async_create_background_task(self.hass, self._async_run(), "roomwise autotune recheck")

    async def _async_run(self) -> None:
        try:
            await self.async_check()
        except Exception:  # noqa: BLE001 - a background job: log it, never take Roomwise down
            _LOGGER.exception("The weekly auto-tune check failed; nothing was changed")
            await self._async_save(CHECK_EVERY)

    async def async_check(self) -> None:
        """Listen, then compare. Returns without a result when the picture is not complete."""
        landmarks, found = recheck_landmarks(self.hass, self.coordinator, dict(self.entry.options))
        if len(landmarks) < DEFAULT_MIN_LANDMARKS or self.coordinator.scanners_silent:
            return
        started = monotonic_time_coarse()
        report = await async_run_autotune(
            self.hass,
            self.coordinator,
            dict(self.entry.options),
            DEFAULT_AUTOTUNE_MINUTES * 60,
            landmarks,
            found.scanners,
            found.area_names,
        )
        for scanner in found.scanners:
            device = self.coordinator.devices.get(scanner.id)
            if device is None or device.last_seen < started:
                _LOGGER.debug("Auto-tune check skipped: %s sent nothing while listening", scanner.name)
                return  # its room would look wrong; look again in an hour

        unsure = self._check_moved(report, found)
        if self._state["suspects"]:
            self._set_proposal(None)
        elif report.recommend:
            self._set_proposal(
                {
                    "created": dt_util.utcnow().timestamp(),
                    "based_on": self._options(BASIS_KEYS),
                    "areas": {s.id: s.area for s in found.scanners},
                    "options": settings_to_options(report, dict(self.entry.options)),
                    "summary": report.summary,
                    "table": result_table(report, found),
                }
            )
        elif report.scored >= DEFAULT_MIN_LANDMARKS:
            self._set_proposal(None)  # the current settings are as good as it gets
        self._show_repairs()
        await self._async_save(CONFIRM_AFTER if unsure else CHECK_EVERY)

    def _check_moved(self, report: TuneReport, found: Discovery) -> bool:
        """Update suspects, moved and baseline. True when a receiver looks moved for the first time."""
        now = {res.landmark.id: res.heard_by for res in report.results}
        areas = {s.id: s.area for s in found.scanners}
        baseline = self._state.setdefault("baseline", {})
        for sid in [sid for sid, known in baseline.items() if sid in areas and known["area"] != areas[sid]]:
            del baseline[sid]  # the user gave it a new room, so a move is no news

        moved, compared = moved_receivers({sid: known["heard"] for sid, known in baseline.items() if sid in areas}, now)
        if len(compared) > 1 and moved == compared:
            # All of them at once is not a move; start again from how things are now.
            moved = set()
            baseline.clear()
        for sid, area in areas.items():
            # Follow slow changes and new or removed devices; only a doubtful receiver keeps the old picture.
            heard = {device: by[sid] for device, by in now.items() if sid in by}
            if sid not in moved and len(heard) >= MOVED_MIN_DEVICES:
                baseline[sid] = {"area": area, "heard": heard}

        confirmed = moved & set(self._state.get("suspects", []))
        self._state["suspects"] = sorted(moved)
        names = {s.id: s.name for s in found.scanners if s.id in confirmed}
        if set(names) != set(self._state.get("moved", {})):
            ir.async_delete_issue(self.hass, DOMAIN, REPAIR_RECEIVER_MOVED)  # news, even if the last one was ignored
        self._state["moved"] = names
        return bool(moved - confirmed)

    def _set_proposal(self, proposal: dict[str, Any] | None) -> None:
        old = self._state.pop("proposal", None)
        if proposal is not None:
            self._state["proposal"] = proposal
        if old is not None and (proposal is None or proposal["options"] != old["options"]):
            # Something else than before: an earlier "ignore" was not about this one.
            ir.async_delete_issue(self.hass, DOMAIN, REPAIR_AUTOTUNE_PROPOSAL)

    def _proposal_applies(self) -> bool:
        """Whether the proposal still fits the settings and rooms it was made for."""
        proposal = self._state.get("proposal")
        if proposal is None or proposal["based_on"] != self._options(BASIS_KEYS):
            return False
        if abs(dt_util.utcnow().timestamp() - proposal["created"]) > PROPOSAL_MAX_AGE:
            return False
        for sid in self.coordinator.scanner_list:
            # Receivers that are not back yet after a restart are not held against it.
            device = self.coordinator.devices.get(sid)
            if device is not None and device.area_id != proposal["areas"].get(sid):
                return False
        return True

    def _show_repairs(self) -> None:
        """Raise or clear both repairs. Raising one that exists keeps the user's "ignore"."""
        for issue_id, found in (
            (REPAIR_AUTOTUNE_PROPOSAL, self._state.get("proposal")),
            (REPAIR_RECEIVER_MOVED, self._state.get("moved")),
        ):
            if found:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    translation_key=issue_id,
                    severity=ir.IssueSeverity.WARNING,
                    is_fixable=True,
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _async_save(self, check_in: float) -> None:
        self._state["next_check"] = dt_util.utcnow().timestamp() + check_in
        await self._store.async_save(self._state)

    def repair_details(self, issue_id: str) -> tuple[Any, dict[str, str]] | None:
        """Give (what exactly is shown, its placeholders) for the repair dialog, or None when it is gone."""
        if issue_id == REPAIR_RECEIVER_MOVED:
            moved = self._state.get("moved")
            if not moved:
                return None
            return sorted(moved), {"receivers": "\n".join(f"- {name}" for name in sorted(moved.values()))}
        proposal = self._state.get("proposal")
        if proposal is None:
            return None
        return proposal["created"], {"summary": proposal["summary"], "table": proposal["table"]}

    async def async_accept(self, issue_id: str, shown: Any) -> bool:
        """The user submitted the repair. False (and nothing changed) when what they saw no longer applies."""
        details = self.repair_details(issue_id)
        current = details is not None and details[0] == shown
        if issue_id == REPAIR_RECEIVER_MOVED:
            if current:
                # Learn these receivers afresh where they are now. No setting changes.
                for sid in self._state.pop("moved"):
                    self._state["baseline"].pop(sid, None)
                self._state["suspects"] = []
                await self._async_save(0)
            return current

        if not current or not self._proposal_applies():
            self._set_proposal(None)
            self._show_repairs()
            await self._async_save(0)
            return False
        options = {**self.entry.options, **self._state.pop("proposal")["options"]}
        # Not a new tuning by hand: the receivers are where they were, so keep the baseline.
        self._state["tuned"] = {key: options.get(key) for key in TUNED_KEYS}
        await self._async_save(CHECK_EVERY)  # before the options change, which reloads Roomwise
        self.hass.config_entries.async_update_entry(self.entry, options=options)
        return True
