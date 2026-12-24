"""Dialogs of the repair issues that the user can fix."""

from homeassistant.components.repairs import (
    ConfirmRepairFlow,
    FlowType,
    RepairsFlow,
    RepairsFlowResult,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .blind.settings import OldSettings
from .const import CALIBRATE
from .coordinator import BlindConfigEntry


class OldSettingsFlow(RepairsFlow):
    """Offers to keep or delete the settings from before Home Assistant."""

    def __init__(self, entry_id: str, name: str) -> None:
        """Remember which blind this is about."""
        self._entry_id = entry_id
        self._name = name

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the choices."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[OldSettings.KEEP.value, OldSettings.CLEAR.value],
            description_placeholders={"name": self._name},
        )

    async def async_step_keep(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Let the old settings run again."""
        return self._decide(OldSettings.KEEP)

    async def async_step_clear(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Delete the old settings."""
        return self._decide(OldSettings.CLEAR)

    def _decide(self, answer: OldSettings) -> RepairsFlowResult:
        # The entry may have been reloaded or removed while the dialog was open.
        entry: BlindConfigEntry | None = self.hass.config_entries.async_get_entry(
            self._entry_id
        )
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        entry.runtime_data.async_decide_old_settings(answer)
        return self.async_create_entry(data={})


class CalibrationFlow(RepairsFlow):
    """Leads to the calibration, which belongs to the options of the blind."""

    def __init__(self, entry_id: str, name: str) -> None:
        """Remember which blind this is about."""
        self._entry_id = entry_id
        self._name = name

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Start. The input only tells which issue this is about."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Explain the problem, and then open the other dialog."""
        if user_input is None:
            return self.async_show_form(
                step_id="confirm", description_placeholders={"name": self._name}
            )
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        flow = await self.hass.config_entries.options.async_init(
            entry.entry_id, data=CALIBRATE
        )
        # The issue goes away once the blind says that it is calibrated.
        return self.async_abort(
            reason="calibration_started",
            next_flow=(FlowType.OPTIONS_FLOW, flow["flow_id"]),
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Create the dialog of an issue."""
    entry_id = str((data or {}).get("entry_id"))
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is not None and issue_id.startswith("old_settings"):
        return OldSettingsFlow(entry_id, entry.title)
    if entry is not None and issue_id.startswith("not_calibrated"):
        return CalibrationFlow(entry_id, entry.title)
    return ConfirmRepairFlow()
