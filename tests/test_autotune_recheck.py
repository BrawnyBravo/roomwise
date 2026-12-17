"""The weekly auto-tune check: opt-in, proposes in a repair, changes nothing without approval."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components.repairs import DOMAIN as REPAIRS_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.roomwise import autotune as at
from custom_components.roomwise import autotune_recheck as rc
from custom_components.roomwise.autotune_ha import CONF_AUTOTUNE_LANDMARKS, Discovery
from custom_components.roomwise.const import (
    CONF_DEVICES,
    CONF_MAX_RADIUS,
    CONF_RSSI_OFFSETS,
    CONF_SCANNER_MAX_RADIUS,
    DOMAIN,
    NAME,
    REPAIR_AUTOTUNE_PROPOSAL,
    REPAIR_RECEIVER_MOVED,
)

SCN_A = "aa:aa:aa:aa:aa:01"
SCN_B = "aa:aa:aa:aa:aa:02"
SCN_NEW = "aa:aa:aa:aa:aa:03"
DEVS = [f"11:22:33:44:55:{n:02x}" for n in range(1, 5)]
NEAR_A = {SCN_A: -60.0, SCN_B: -85.0}
NEAR_B = {SCN_A: -85.0, SCN_B: -60.0}
NORMAL = [NEAR_A, NEAR_A, NEAR_B, NEAR_B]
A_MOVED = [{SCN_A: -85.0, SCN_B: -85.0}, {SCN_A: -85.0, SCN_B: -85.0}, {SCN_A: -60.0, SCN_B: -60.0}, NEAR_B]
BETTER = {SCN_A: 3, SCN_B: -6}


def _report(offsets=None, heard=NORMAL, scored=4) -> at.TuneReport:
    """A finished run; offsets given means they are recommended."""
    current = at.Settings(-55.0, 3.0, 20.0, {SCN_A: 0, SCN_B: 0})
    proposed = at.Settings(-55.0, 3.0, 20.0, offsets) if offsets else current.copy()
    results = [
        at.LandmarkResult(at.Landmark(dev, "kitchen", f"Lamp {i}"), i < scored, "", heard_by=dict(heard[i]))
        for i, dev in enumerate(DEVS)
    ]
    return at.TuneReport(current, proposed, results, scored, 2, 4 if offsets else 2, bool(offsets), "4 of 4 (was 2).")


class House:
    """Two receivers, four fixed devices, and the result of the next listening run."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.entry: MockConfigEntry | None = None
        self.result: at.TuneReport | Exception = _report()
        self.runs = 0
        self.while_listening = None
        self.areas = {SCN_A: "kitchen", SCN_B: "office"}
        self.offline: set[str] = set()

    def discover(self, hass, coordinator) -> Discovery:
        return Discovery(
            landmarks=[at.Landmark(dev, "kitchen", f"Lamp {i}") for i, dev in enumerate(DEVS)],
            scanners=[
                at.Scanner(SCN_A, self.areas[SCN_A], "Kitchen proxy"),
                at.Scanner(SCN_B, self.areas[SCN_B], "Office proxy"),
            ],
            landmark_names={dev: f"Lamp {i}" for i, dev in enumerate(DEVS)},
            area_names={"kitchen": "Kitchen", "office": "Office"},
        )

    async def run(self, hass, coordinator, options, seconds, landmarks, scanners, area_names=None):
        assert seconds == 600
        self.runs += 1
        for sid in (SCN_A, SCN_B):
            device = coordinator._get_or_create_device(sid)
            device.last_seen = 0 if sid in self.offline else monotonic_time_coarse() + 1
        if self.while_listening is not None:
            await self.while_listening()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def start(self, on=True, **options) -> None:
        self.entry = MockConfigEntry(
            domain=DOMAIN, data={"source": "user"}, options={rc.CONF_AUTOTUNE_RECHECK: on, **options}, title=NAME
        )
        self.entry.add_to_hass(self.hass)
        await async_setup_component(self.hass, REPAIRS_DOMAIN, {})
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    @property
    def recheck(self) -> rc.AutotuneRecheck:
        return self.entry.runtime_data.recheck

    @property
    def state(self) -> dict:
        return self.recheck._state

    async def check(self, result=None) -> None:
        if result is not None:
            self.result = result
        await self.recheck.async_check()

    async def restart(self) -> None:
        """Unload and set up again, reading what was saved."""
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        assert await self.hass.config_entries.async_setup(self.entry.entry_id)
        await self.hass.async_block_till_done()

    def issue(self, issue_id=REPAIR_AUTOTUNE_PROPOSAL):
        return ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)

    async def open(self, issue_id=REPAIR_AUTOTUNE_PROPOSAL):
        manager = self.hass.data[REPAIRS_DOMAIN]["flow_manager"]
        return await manager.async_init(DOMAIN, context={"issue_id": issue_id})

    async def submit(self, result):
        manager = self.hass.data[REPAIRS_DOMAIN]["flow_manager"]
        result = await manager.async_configure(result["flow_id"], {})
        await self.hass.async_block_till_done()
        return result

    def due_in(self) -> float:
        return self.state["next_check"] - dt_util.utcnow().timestamp()


@pytest.fixture
async def house(hass: HomeAssistant, hass_storage):
    this = House(hass)
    with (
        patch.object(rc, "discover", side_effect=this.discover),
        patch.object(rc, "async_run_autotune", side_effect=this.run),
    ):
        yield this


async def _tick(hass: HomeAssistant, freezer, step: timedelta) -> None:
    freezer.tick(step)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


# ---------------------------------------------------------------- when it runs


async def test_off_by_default_does_nothing(hass: HomeAssistant, house: House, hass_storage, freezer):
    house.result = _report(BETTER)
    await house.start()
    hass.config_entries.async_update_entry(house.entry, options={})
    await hass.async_block_till_done()
    assert house.recheck is None
    await _tick(hass, freezer, timedelta(days=30))
    assert house.runs == 0
    assert house.issue() is None
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert rc.STORAGE_KEY not in hass_storage
    assert dict(house.entry.options) == {}


async def test_first_check_after_an_hour_then_weekly_across_restarts(hass: HomeAssistant, house: House, freezer):
    await house.start()
    assert house.runs == 0
    await _tick(hass, freezer, timedelta(minutes=61))
    assert house.runs == 1
    await _tick(hass, freezer, timedelta(days=4))
    await house.restart()
    await _tick(hass, freezer, timedelta(minutes=61))
    assert house.runs == 1
    await _tick(hass, freezer, timedelta(days=3))
    assert house.runs == 2


async def test_a_wrong_clock_cannot_put_it_off_for_ever(hass: HomeAssistant, house: House, freezer):
    await house.start()
    house.state["next_check"] = dt_util.utcnow().timestamp() + 10 * rc.CHECK_EVERY
    await _tick(hass, freezer, timedelta(minutes=61))
    assert house.runs == 1


async def test_checks_never_overlap_and_stop_on_unload(hass: HomeAssistant, house: House, freezer):
    house.while_listening = asyncio.Event().wait  # listens for ever
    await house.start()
    for _ in range(2):
        freezer.tick(timedelta(minutes=61))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert house.runs == 1
    task = house.recheck._task
    assert await hass.config_entries.async_unload(house.entry.entry_id)
    assert task.cancelled()


async def test_a_failed_check_is_logged_and_tried_next_week(hass: HomeAssistant, house: House, freezer, caplog):
    house.result = RuntimeError("boom")
    await house.start()
    before = dict(house.entry.options)
    await _tick(hass, freezer, timedelta(minutes=61))
    assert "The weekly auto-tune check failed" in caplog.text
    assert house.due_in() > 6 * 24 * 3600
    assert dict(house.entry.options) == before


# ---------------------------------------------------------------- not enough to go on


async def test_too_few_fixed_devices_does_not_listen(hass: HomeAssistant, house: House):
    kitchen = ar.async_get(hass).async_create("Kitchen")
    await house.start(**{CONF_AUTOTUNE_LANDMARKS: {DEVS[0]: kitchen.id, DEVS[1]: kitchen.id}})
    await house.check(_report(BETTER))
    assert house.runs == 0
    assert house.issue() is None


async def test_too_few_readings_proposes_nothing(hass: HomeAssistant, house: House):
    """Uses the real tuner: two devices heard is not enough, whatever they say."""
    heard = {dev: {SCN_A: -80.0, SCN_B: -60.0} for dev in DEVS[:2]}
    found = house.discover(hass, None)
    report = at.evaluate(found.landmarks, found.scanners, None, at.Settings(-55.0, 3.0, 20.0), medians=heard)
    await house.start()
    await house.check(report)
    assert house.runs == 1
    assert house.issue() is None
    assert house.state["baseline"] == {}


async def test_too_few_readings_leaves_an_earlier_proposal_alone(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    await house.check(_report(scored=2))
    assert house.issue() is not None


async def test_waits_while_a_receiver_is_quiet(hass: HomeAssistant, house: House):
    await house.start()
    house.entry.runtime_data.coordinator._scanners_silent = ["Office proxy"]
    await house.check(_report(BETTER))
    assert house.runs == 0


async def test_a_receiver_that_drops_out_while_listening_spoils_the_check(hass: HomeAssistant, house: House):
    await house.start()
    house.offline = {SCN_B}
    await house.check(_report(BETTER))
    assert house.runs == 1
    assert house.issue() is None
    assert "next_check" not in house.state  # tried again in an hour


async def test_uses_the_devices_the_user_confirmed(hass: HomeAssistant, house: House):
    kitchen = ar.async_get(hass).async_create("Kitchen")
    unheard = "99:99:99:99:99:99"
    saved = {DEVS[0].upper(): kitchen.id, DEVS[1]: "a-deleted-room", DEVS[2]: kitchen.id, unheard: kitchen.id}
    options = {CONF_AUTOTUNE_LANDMARKS: saved, CONF_DEVICES: [DEVS[2].upper()]}
    await house.start(**options)
    landmarks, found = rc.recheck_landmarks(hass, house.entry.runtime_data.coordinator, options)
    assert landmarks == [at.Landmark(DEVS[0], kitchen.id, "Lamp 0"), at.Landmark(unheard, kitchen.id, unheard)]
    assert found.area_names[kitchen.id] == "Kitchen"


async def test_guessed_matches_are_not_used_without_confirmation(hass: HomeAssistant, house: House):
    await house.start()
    found = house.discover(hass, None)
    found.how[DEVS[0]] = "matched from its network address, please check"
    with patch.object(rc, "discover", return_value=found):
        landmarks, _ = rc.recheck_landmarks(hass, house.entry.runtime_data.coordinator, {})
    assert [lm.id for lm in landmarks] == DEVS[1:]


# ---------------------------------------------------------------- the proposal


async def test_approve_applies_and_reset_undoes_it(hass: HomeAssistant, house: House):
    await house.start(**{CONF_RSSI_OFFSETS: {"cc:cc:cc:cc:cc:cc": 4}, CONF_DEVICES: ["77:77:77:77:77:77"]})
    before = dict(house.entry.options)
    report = _report(BETTER)
    report.proposed.radii = {SCN_A: 4.0}
    await house.check(report)
    assert dict(house.entry.options) == before  # a proposal alone changes nothing
    assert house.issue().is_fixable

    result = await house.open()
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["summary"] == "4 of 4 (was 2)."
    table = result["description_placeholders"]["table"]
    assert "| Kitchen |" in table
    assert "Office proxy" in table
    assert dict(house.entry.options) == before  # looking changes nothing either

    result = await house.submit(result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(house.entry.options) == {
        **before,
        CONF_RSSI_OFFSETS: {"cc:cc:cc:cc:cc:cc": 4, **BETTER},
        CONF_SCANNER_MAX_RADIUS: {SCN_A: 4.0},
    }
    assert house.issue() is None
    assert house.entry.runtime_data.coordinator.options[CONF_RSSI_OFFSETS][SCN_B] == -6  # live after the reload
    assert house.state["baseline"].keys() == {SCN_A, SCN_B}  # still knows where they were

    flow = await hass.config_entries.options.async_init(house.entry.entry_id)
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], {"next_step_id": "autotune_reset"})
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"reset_scanner_max_radius": True, "reset_rssi_offsets": True}
    )
    await hass.async_block_till_done()
    assert house.entry.options[CONF_RSSI_OFFSETS] == {}
    assert CONF_SCANNER_MAX_RADIUS not in house.entry.options
    assert house.entry.options[rc.CONF_AUTOTUNE_RECHECK] is True


async def test_closing_or_ignoring_changes_nothing(hass: HomeAssistant, house: House):
    await house.start()
    before = dict(house.entry.options)
    await house.check(_report(BETTER))
    result = await house.open()
    hass.data[REPAIRS_DOMAIN]["flow_manager"].async_abort(result["flow_id"])
    assert house.issue() is not None
    assert dict(house.entry.options) == before

    ir.async_ignore_issue(hass, DOMAIN, REPAIR_AUTOTUNE_PROPOSAL, True)
    await house.check(_report(BETTER))  # the same again next week stays ignored
    assert house.issue().dismissed_version is not None
    await house.restart()
    assert house.issue().dismissed_version is not None
    await house.check(_report({SCN_A: 5, SCN_B: 0}))  # a different one does not
    assert house.issue().dismissed_version is None
    assert dict(house.entry.options) == before


async def test_restart_between_proposal_and_approval(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    # A real restart forgets the repair itself; only our own storage brings it back.
    assert await hass.config_entries.async_unload(house.entry.entry_id)
    ir.async_delete_issue(hass, DOMAIN, REPAIR_AUTOTUNE_PROPOSAL)
    assert await hass.config_entries.async_setup(house.entry.entry_id)
    await hass.async_block_till_done()
    assert house.issue().active
    result = await house.submit(await house.open())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert house.entry.options[CONF_RSSI_OFFSETS] == BETTER
    await house.restart()
    assert house.issue() is None  # and it does not come back


async def test_withdrawn_when_current_settings_are_good_again(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    await house.check(_report())
    assert house.issue() is None


async def test_changed_settings_withdraw_it(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    opened = await house.open()
    hass.config_entries.async_update_entry(house.entry, options={**house.entry.options, CONF_MAX_RADIUS: 8.0})
    await hass.async_block_till_done()
    assert house.issue() is None
    result = await house.submit(opened)  # the dialog was still open
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "outdated")
    assert CONF_RSSI_OFFSETS not in house.entry.options


async def test_unrelated_settings_do_not_withdraw_it_and_are_kept(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    options = {**house.entry.options, CONF_DEVICES: ["77:77:77:77:77:77"]}
    hass.config_entries.async_update_entry(house.entry, options=options)
    await hass.async_block_till_done()
    result = await house.submit(await house.open())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(house.entry.options) == {**options, CONF_RSSI_OFFSETS: BETTER}


@pytest.mark.parametrize("change", ["nothing", "room", "age", "new receiver"])
async def test_stale_at_approval_changes_nothing(hass: HomeAssistant, house: House, freezer, change):
    await house.start()
    before = dict(house.entry.options)
    coordinator = house.entry.runtime_data.coordinator
    await house.check(_report(BETTER))
    for sid, area in house.areas.items():
        coordinator.devices[sid].area_id = area
    opened = await house.open()
    receivers = {SCN_A, SCN_B}
    if change == "room":
        coordinator.devices[SCN_A].area_id = "attic"
    elif change == "age":
        freezer.tick(timedelta(days=15))
    elif change == "new receiver":
        coordinator._get_or_create_device(SCN_NEW).area_id = "attic"
        receivers.add(SCN_NEW)
    with patch.object(coordinator, "_scanner_list", receivers):
        result = await house.submit(opened)
    if change == "nothing":  # the same steps do apply when nothing changed
        assert house.entry.options[CONF_RSSI_OFFSETS] == BETTER
        return
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "outdated")
    assert dict(house.entry.options) == before
    assert house.issue() is None
    assert house.due_in() <= 0  # checked again at the next look


async def test_a_newer_proposal_is_not_applied_unseen(hass: HomeAssistant, house: House, freezer):
    await house.start()
    before = dict(house.entry.options)
    await house.check(_report(BETTER))
    opened = await house.open()
    freezer.tick(timedelta(days=7))
    await house.check(_report({SCN_A: 9, SCN_B: 9}))
    result = await house.submit(opened)
    assert result["reason"] == "outdated"
    assert dict(house.entry.options) == before


async def test_dialog_without_anything_behind_it(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report(BETTER))
    house.state.pop("proposal")
    assert (await house.open())["reason"] == "outdated"
    assert await hass.config_entries.async_unload(house.entry.entry_id)
    assert (await house.open())["reason"] == "not_running"


# ---------------------------------------------------------------- a moved receiver


async def _moved_house(house: House) -> None:
    await house.start()
    await house.check(_report())
    await house.check(_report(BETTER, A_MOVED))


async def test_moved_receiver_is_reported_after_two_checks(hass: HomeAssistant, house: House):
    await _moved_house(house)
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert 0 < house.due_in() <= rc.CONFIRM_AFTER  # a day later, not a week
    assert house.issue() is None  # no tuning on a doubtful receiver
    before = dict(house.entry.options)

    await house.restart()
    await house.check()
    assert house.issue(REPAIR_RECEIVER_MOVED) is not None
    assert house.issue() is None
    assert house.due_in() > rc.CONFIRM_AFTER
    await house.restart()

    result = await house.open(REPAIR_RECEIVER_MOVED)
    assert result["description_placeholders"] == {"receivers": "- Kitchen proxy"}
    result = await house.submit(result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(house.entry.options) == before
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert house.due_in() <= 0

    await house.check()  # the new position is normal now, so tuning is offered again
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert house.issue() is not None


async def test_moved_receiver_dialog_that_is_outdated(hass: HomeAssistant, house: House):
    await _moved_house(house)
    await house.check()
    opened = await house.open(REPAIR_RECEIVER_MOVED)
    await house.check(_report())  # it is back where it was
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert (await house.submit(opened))["reason"] == "outdated"


async def test_one_odd_check_is_forgotten(hass: HomeAssistant, house: House):
    await _moved_house(house)
    await house.check(_report())
    await house.check(_report(heard=A_MOVED))
    assert house.issue(REPAIR_RECEIVER_MOVED) is None


async def test_slow_drift_is_not_a_move(hass: HomeAssistant, house: House):
    """3 dB a week adds up to 18 dB, but it never jumps."""
    await house.start()
    for week in range(7):
        heard = [{SCN_A: by[SCN_A] - 3 * week, SCN_B: by[SCN_B]} for by in NORMAL]
        await house.check(_report(heard=heard))
        assert house.state["suspects"] == []


async def test_ignored_move_stays_ignored(hass: HomeAssistant, house: House):
    await _moved_house(house)
    await house.check()
    ir.async_ignore_issue(hass, DOMAIN, REPAIR_RECEIVER_MOVED, True)
    await house.check()
    assert house.issue(REPAIR_RECEIVER_MOVED).dismissed_version is not None
    assert house.issue() is None  # and suggestions stay paused, as the repair says


async def test_receiver_given_a_new_room_is_not_reported(hass: HomeAssistant, house: House):
    await _moved_house(house)
    house.areas[SCN_A] = "office"
    await house.check()
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    assert house.state["baseline"][SCN_A]["area"] == "office"
    assert house.issue() is not None


async def test_everything_changed_at_once_is_not_a_move(hass: HomeAssistant, house: House):
    await house.start()
    await house.check(_report())
    louder = [{sid: rssi + 15 for sid, rssi in heard.items()} for heard in NORMAL]
    for _ in range(2):
        await house.check(_report(heard=louder))
        assert house.issue(REPAIR_RECEIVER_MOVED) is None
        assert house.state["suspects"] == []
    assert house.state["baseline"][SCN_A]["heard"][DEVS[0]] == -45.0


async def test_tuning_by_hand_starts_the_comparison_again(hass: HomeAssistant, house: House):
    await _moved_house(house)
    await house.check()
    hass.config_entries.async_update_entry(house.entry, options={**house.entry.options, CONF_RSSI_OFFSETS: {SCN_A: 2}})
    await hass.async_block_till_done()
    assert house.issue(REPAIR_RECEIVER_MOVED) is None
    await house.check()
    assert house.issue(REPAIR_RECEIVER_MOVED) is None


# ---------------------------------------------------------------- switching it on and off


async def test_switch_on_and_off_in_the_options(hass: HomeAssistant, house: House, hass_storage):
    await house.start(on=False)

    async def switch(on: bool):
        with patch("custom_components.roomwise.autotune_recheck.discover", side_effect=house.discover):
            flow = await hass.config_entries.options.async_init(house.entry.entry_id)
            flow = await hass.config_entries.options.async_configure(
                flow["flow_id"], {"next_step_id": "autotune_recheck"}
            )
        assert flow["step_id"] == "autotune_recheck"
        assert flow["description_placeholders"] == {"device_count": "4", "min_devices": "3", "minutes": "10"}
        assert [key.default() for key in flow["data_schema"].schema] == [not on]
        await hass.config_entries.options.async_configure(flow["flow_id"], {rc.CONF_AUTOTUNE_RECHECK: on})
        await hass.async_block_till_done()

    await switch(True)
    await house.check(_report(BETTER))
    assert house.issue() is not None
    assert rc.STORAGE_KEY in hass_storage
    await switch(False)
    assert house.recheck is None
    assert house.issue() is None
    assert rc.STORAGE_KEY not in hass_storage
    assert CONF_RSSI_OFFSETS not in house.entry.options


async def test_removing_roomwise_clears_everything(hass: HomeAssistant, house: House, hass_storage):
    await house.start()
    await house.check(_report(BETTER))
    await hass.config_entries.async_remove(house.entry.entry_id)
    await hass.async_block_till_done()
    assert house.issue() is None
    assert rc.STORAGE_KEY not in hass_storage
