"""Repair dialogs: approve a weekly auto-tune proposal, or confirm that a receiver was moved."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .autotune_recheck import AutotuneRecheck


class RecheckRepairFlow(RepairsFlow):
    """Show what the weekly check found; Submit accepts exactly what was shown."""

    def __init__(self, issue_id: str) -> None:
        super().__init__()
        self._about = issue_id
        self._shown: Any = None

    def _recheck(self) -> AutotuneRecheck | None:
        # Looked up every time: a reload while the dialog is open replaces it.
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            return entry.runtime_data.recheck
        return None

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """Go straight to the confirm step."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None):
        """Show the details, then accept them."""
        recheck = self._recheck()
        if recheck is None:
            return self.async_abort(reason="not_running")
        if user_input is not None:
            if await recheck.async_accept(self._about, self._shown):
                return self.async_create_entry(data={})
            return self.async_abort(reason="outdated")
        details = recheck.repair_details(self._about)
        if details is None:
            return self.async_abort(reason="outdated")
        self._shown, placeholders = details
        return self.async_show_form(
            step_id="confirm", data_schema=vol.Schema({}), description_placeholders=placeholders
        )


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None) -> RepairsFlow:
    """Create the dialog for one of our fixable repairs."""
    return RecheckRepairFlow(issue_id)
