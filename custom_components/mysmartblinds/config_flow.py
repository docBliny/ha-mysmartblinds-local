"""Dialogs that add blinds, replace their keys, and calibrate them."""

import asyncio
from collections import Counter
from collections.abc import Callable, Coroutine, Mapping
from contextlib import nullcontext
from dataclasses import replace
from enum import Enum, StrEnum
import logging
from typing import Any, override

from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_last_service_info,
    async_scanner_count,
)
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_IGNORE,
    SOURCE_IMPORT,
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigFlow,
    ConfigFlowResult,
    FlowType,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import probatio

from .blind.calibration import Calibration, Position, SaveResult
from .blind.client import USER_POLICY, BlindClient
from .blind.codecs import decode_advertisement
from .blind.const import LOCAL_NAME, SERVICE_DATA_UUID, StatusFlag
from .blind.exceptions import (
    BlindAuthError,
    BlindBusyError,
    BlindConnectionError,
    BlindError,
    BlindKeyNotSavedError,
    BlindLowVoltageError,
    BlindMovedError,
    BlindMoveError,
    BlindUnknownKeyError,
    BlindUnsupportedError,
)
from .blind.models import BlindState
from .const import (
    CALIBRATE,
    CLOSE_DOWN,
    CLOSE_UP,
    CONF_CLOSE_DIRECTION,
    CONF_KEY,
    CONF_OPEN_POSITION,
    DEFAULT_OPEN_POSITION,
    DOMAIN,
)
from .coordinator import (
    DATA_FIRST_STATES,
    BlindConfigEntry,
    BlindCoordinator,
    create_client,
)
from .importer import (
    FoundBlind,
    InvalidBackupError,
    NoBlindsError,
    parse_address,
    parse_key,
    read_backup,
)
from .keys import async_remembered_keys
from .pairing import (
    PairedBlind,
    async_load_again,
    async_offer_again,
    async_pair,
    async_wait_for_pull,
    configured_blind,
    loaded_coordinator,
)

_LOGGER = logging.getLogger(__name__)

CONF_BACKUP = "backup"
CONF_BLINDS = "blinds"
CONF_STATE = "state"
CONF_OTHER_BLIND = "other_blind"
CONF_HAS_KEY = "has_key"

_KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_DIRECTION_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[CLOSE_DOWN, CLOSE_UP],
        translation_key=CONF_CLOSE_DIRECTION,
        mode=SelectSelectorMode.LIST,
    )
)
_IMPORT_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_BACKUP): FileSelector(
            FileSelectorConfig(accept=".json,application/json")
        )
    }
)
_KEY_SCHEMA = probatio.Schema({probatio.Required(CONF_KEY): _KEY_SELECTOR})
# For someone who finds the key after all.
_RETRY_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_HAS_KEY, default=False): BooleanSelector()}
)
_MANUAL_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_NAME): TextSelector(),
        probatio.Required(CONF_ADDRESS): TextSelector(),
        # Home Assistant may still know it.
        probatio.Optional(CONF_KEY): _KEY_SELECTOR,
        probatio.Required(
            CONF_CLOSE_DIRECTION, default=CLOSE_DOWN
        ): _DIRECTION_SELECTOR,
    }
)


class Result(Enum):
    """Why a blind cannot be added. The values are also error keys of the forms."""

    REJECTED = "key_rejected"
    RESET = "was_reset"
    BUSY = "being_calibrated"
    UNREACHABLE = "unreachable"
    UNKNOWN = "unknown"


class Failure(StrEnum):
    """Why pairing failed. The values are error keys of the forms."""

    NO_PULL = "no_pull"
    UNKNOWN_KEY = "still_paired"
    NOT_SAVED = "key_not_saved"
    UNREACHABLE = "unreachable"
    BUSY = "being_calibrated"
    UNKNOWN = "unknown"


def _read_uploaded_backup(hass: HomeAssistant, file_id: str) -> list[FoundBlind]:
    """Read an uploaded file and delete it, as it contains keys."""
    with process_uploaded_file(hass, file_id) as path:
        return read_backup(path)


def _label(blind: FoundBlind) -> str:
    """Describe a blind. Several rooms may have one with the same name."""
    place = f"{blind.room}, {blind.address}" if blind.room else blind.address
    return f"{blind.name} ({place})"


async def _async_try_key(client: BlindClient, name: str) -> Result | BlindState:
    """Unlock a blind and return what it reports, or what went wrong."""
    try:
        return await client.read(USER_POLICY, details=True)
    except BlindAuthError as err:
        return Result.RESET if err.was_reset else Result.REJECTED
    except BlindConnectionError as err:
        _LOGGER.debug("%s: %s", name, err)
        return Result.UNREACHABLE
    except BlindError:
        # The client has logged the details.
        return Result.UNKNOWN
    except Exception:
        _LOGGER.exception("%s: unexpected error", name)
        return Result.UNKNOWN
    finally:
        await client.close()


class BlindConfigFlow(ConfigFlow, domain=DOMAIN):
    """Adds blinds, and replaces their keys."""

    VERSION = 1

    def __init__(self) -> None:
        """Start without any blinds."""
        self._found: dict[str, FoundBlind] = {}
        self._direction = CLOSE_DOWN
        self._results: dict[str, Result | BlindState] = {}
        self._client: BlindClient | None = None
        self._task: asyncio.Task[None] | None = None
        # The blind that this is about. None means any blind.
        self._address: str | None = None
        self._name = ""
        # Blinds of someone else, whose cord was pulled at the same time.
        self._skipped: set[str] = set()
        # Whether to show how to reset a blind while waiting for its signal.
        self._shows_reset = False
        self._pulled: BluetoothServiceInfoBleak | None = None
        self._paired: PairedBlind | None = None
        self._failure: Failure | None = None
        self._is_pairing = False
        self._added_state: BlindState | None = None
        # The discovered blind that this dialog was opened for.
        self._discovered: str | None = None
        self._known_keys_are_wrong = False

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: BlindConfigEntry) -> BlindOptionsFlow:
        """Return the options flow."""
        return BlindOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose how to get the key of a blind."""
        if not async_scanner_count(self.hass, connectable=True):
            return self.async_abort(reason="no_bluetooth")
        return self.async_show_menu(
            step_id="user",
            menu_options=["pair", "import_backup", "manual", "reset_help"],
        )

    # Several blinds at once

    async def async_step_import_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add blinds from the backup file of the app."""
        errors: dict[str, str] = {}
        if user_input is not None and (
            found := await self._async_read_backup(user_input[CONF_BACKUP], errors)
        ):
            configured = self._async_current_ids(include_ignore=False)
            self._found = {
                blind.address: blind
                for blind in found
                if blind.address not in configured
            }
            if not self._found:
                return self.async_abort(reason="already_configured")
            return await self.async_step_select()
        return self.async_show_form(
            step_id="import_backup", data_schema=_IMPORT_SCHEMA, errors=errors
        )

    async def _async_read_backup(
        self, file_id: str, errors: dict[str, str]
    ) -> list[FoundBlind]:
        """Return the blinds in an uploaded file, or say what is wrong with it."""
        try:
            return await self.hass.async_add_executor_job(
                _read_uploaded_backup, self.hass, file_id
            )
        except InvalidBackupError:
            errors[CONF_BACKUP] = "not_a_backup"
        except NoBlindsError:
            errors[CONF_BACKUP] = "no_blinds_found"
        except ValueError, OSError:
            # For example, the page was open for so long that the file is gone.
            errors[CONF_BACKUP] = "upload_failed"
        return []

    async def async_step_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose which blinds to add."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if chosen := user_input[CONF_BLINDS]:
                self._found = {address: self._found[address] for address in chosen}
                self._direction = user_input[CONF_CLOSE_DIRECTION]
                return await self.async_step_connect()
            errors[CONF_BLINDS] = "none_selected"
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_BLINDS, default=list(self._found)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=blind.address,
                                label=_label(blind),
                            )
                            for blind in self._found.values()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                probatio.Required(
                    CONF_CLOSE_DIRECTION, default=CLOSE_DOWN
                ): _DIRECTION_SELECTOR,
            }
        )
        return self.async_show_form(step_id="select", data_schema=schema, errors=errors)

    async def async_step_connect(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Try all keys while showing progress."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_try_all(), "mysmartblinds key check"
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="connect",
                progress_action="connect",
                description_placeholders={"count": str(len(self._found))},
                progress_task=self._task,
            )
        return self.async_show_progress_done(next_step_id="finish")

    async def _async_try_all(self) -> None:
        async def try_one(blind: FoundBlind) -> None:
            try:
                result = await self._async_try_blind(blind)
            except Exception:
                _LOGGER.exception("%s: unexpected error", blind.name)
                result = Result.UNKNOWN
            self._results[blind.address] = result
            self.async_update_progress(len(self._results) / len(self._found))

        await asyncio.gather(*(try_one(blind) for blind in list(self._found.values())))

    async def _async_try_blind(self, blind: FoundBlind) -> Result | BlindState:
        """Try the key in the backup, and then those that Home Assistant remembers.

        A blind that was paired after the backup was made has a newer key.
        """
        client = create_client(self.hass, blind.name, blind.address, blind.key)
        result = await _async_try_key(client, blind.name)
        if result is not Result.REJECTED:
            return result
        for key in await async_remembered_keys(self.hass, blind.address):
            if key == blind.key:
                continue
            client = create_client(self.hass, blind.name, blind.address, key)
            result = await _async_try_key(client, blind.name)
            if result is not Result.REJECTED:
                self._found[blind.address] = replace(blind, key=key)
                break
        return result

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the blinds that answered, and tell the user about the others."""
        added: list[str] = []
        names: dict[Result, list[str]] = {result: [] for result in Result}
        counts = Counter(blind.name for blind in self._found.values())
        for address, result in self._results.items():
            blind = self._found[address]
            name = blind.name if counts[blind.name] == 1 else _label(blind)
            if isinstance(result, Result):
                names[result].append(name)
                continue
            flow = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data={
                    CONF_ADDRESS: blind.address,
                    CONF_NAME: blind.name,
                    CONF_KEY: blind.key,
                    CONF_CLOSE_DIRECTION: self._direction,
                    CONF_STATE: result,
                },
            )
            # Otherwise, it was added in another way meanwhile.
            if flow["type"] is FlowResultType.CREATE_ENTRY:
                added.append(name)

        def listed(*results: Result) -> str:
            return ", ".join(n for r in results for n in names[r]) or "–"

        return self.async_abort(
            reason="import_finished",
            description_placeholders={
                "added": ", ".join(added) or "–",
                "unreachable": listed(Result.UNREACHABLE, Result.UNKNOWN),
                "rejected": listed(Result.REJECTED),
                "reset": listed(Result.RESET),
            },
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry of one blind that async_step_finish verified."""
        entry = await self.async_set_unique_id(
            import_data[CONF_ADDRESS], raise_on_progress=False
        )
        # An ignored entry is replaced by the new one.
        if entry is not None and entry.source != SOURCE_IGNORE:
            return self.async_abort(reason="already_configured")
        return self._create_entry(
            FoundBlind(
                import_data[CONF_ADDRESS], import_data[CONF_NAME], import_data[CONF_KEY]
            ),
            import_data[CONF_CLOSE_DIRECTION],
            import_data[CONF_STATE],
        )

    @callback
    @override
    def async_remove(self) -> None:
        """Disconnect if the user closes the dialog while keys are being tried.

        Pairing goes on. The blind is offered again afterwards, as it has a key.
        """
        if self._task is not None:
            self._task.cancel()
        if self._client is not None:
            self.hass.async_create_task(self._client.close())
        if self._address and self._is_pairing:
            async_offer_again(self.hass, self._address)
        if self._discovered and self._discovered != self._address:
            # The user has pulled the cord of another one.
            async_offer_again(self.hass, self._discovered)

    # A new key for a blind that was added before

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Ask for a new key after the blind rejected the old one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose how to get a working key."""
        return self._show_key_menu("reauth_confirm", self._get_reauth_entry())

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the key because the user wants to."""
        return self._show_key_menu("reconfigure", self._get_reconfigure_entry())

    def _show_key_menu(self, step_id: str, entry: BlindConfigEntry) -> ConfigFlowResult:
        self._address = entry.data[CONF_ADDRESS]
        self._name = entry.title
        return self.async_show_menu(
            step_id=step_id,
            menu_options=["new_key_backup", "new_key", "reset_help"],
            description_placeholders={CONF_NAME: entry.title},
        )

    async def async_step_new_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the key by one that the user knows."""
        if (entry := self._entry()) is None:
            return self.async_abort(reason="entry_removed")
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                key = parse_key(user_input[CONF_KEY])
            except ValueError:
                errors[CONF_KEY] = "invalid_key"
            else:
                if result := await self._async_replace_key(entry, key, errors):
                    return result
        return self.async_show_form(
            step_id="new_key",
            data_schema=_KEY_SCHEMA,
            description_placeholders={CONF_NAME: entry.title},
            errors=errors,
        )

    async def async_step_new_key_backup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the key by the one in a newer backup of the app."""
        if (entry := self._entry()) is None:
            return self.async_abort(reason="entry_removed")
        errors: dict[str, str] = {}
        if user_input is not None and (
            found := await self._async_read_backup(user_input[CONF_BACKUP], errors)
        ):
            keys = {blind.address: blind.key for blind in found}
            if (key := keys.get(entry.data[CONF_ADDRESS])) is None:
                errors[CONF_BACKUP] = "not_in_backup"
            elif result := await self._async_replace_key(entry, key, errors):
                return result
        return self.async_show_form(
            step_id="new_key_backup",
            data_schema=_IMPORT_SCHEMA,
            errors=errors,
            description_placeholders={CONF_NAME: entry.title},
        )

    def _entry(self) -> BlindConfigEntry | None:
        """Return the entry that needs a new key, which may be gone by now."""
        entry: BlindConfigEntry | None = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return entry

    async def _async_replace_key(
        self, entry: BlindConfigEntry, key: str, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Try a key and use it, or say what is wrong with it."""
        address = entry.data[CONF_ADDRESS]
        self._client = create_client(self.hass, entry.title, address, key)
        coordinator = loaded_coordinator(entry)
        if coordinator is not None and coordinator.is_calibrating:
            return self.async_abort(reason=Result.BUSY.value)
        try:
            # A blind accepts one connection, which a command may be using.
            async with coordinator.client.paused() if coordinator else nullcontext():
                result = await _async_try_key(self._client, entry.title)
                if configured_blind(self.hass, address) is not entry:
                    return self.async_abort(reason="entry_removed")
                if (
                    not isinstance(result, Result)
                    and coordinator is not None
                    and coordinator is loaded_coordinator(entry)
                ):
                    coordinator.async_use_key(key, result)
                    return self.async_update_and_abort(
                        entry, data_updates={CONF_KEY: key}
                    )
        except BlindBusyError:
            # Someone has started a calibration meanwhile.
            return self.async_abort(reason=Result.BUSY.value)
        if not isinstance(result, Result):
            self.hass.data.setdefault(DATA_FIRST_STATES, {})[address] = result
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_KEY: key}
            )
        if result is Result.RESET:
            return self._show_reset_help(result.value)
        errors["base"] = result.value
        return None

    # A single blind

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add one blind by its address and key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                address = parse_address(user_input[CONF_ADDRESS])
            except ValueError:
                errors[CONF_ADDRESS] = "invalid_address"
            else:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                if result := await self._async_add(address, user_input, errors):
                    return result
                if errors.get("base") == Result.RESET.value:
                    self._address = address
                    return self._show_reset_help(Result.RESET.value)
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(
                _MANUAL_SCHEMA, _without_key(user_input)
            ),
            errors=errors,
        )

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a blind that was heard."""
        data = discovery_info.service_data.get(SERVICE_DATA_UUID)
        if (
            data is not None
            and decode_advertisement(data, discovery_info.address) is None
            and discovery_info.name != LOCAL_NAME
        ):
            # The scanner mixed the scan response of a blind into another device.
            return self.async_abort(reason="not_a_blind")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = self._discovered = discovery_info.address
        self.context["title_placeholders"] = {
            CONF_NAME: _default_name(discovery_info.address)
        }
        return await self.async_step_discovered()

    async def async_step_discovered(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose how to get the key, unless it is still known.

        Home Assistant runs this as soon as it hears the blind, and again whenever
        the user opens the dialog. So it must not start anything by itself.
        """
        assert self._address is not None
        if not self._known_keys_are_wrong and await async_remembered_keys(
            self.hass, self._address
        ):
            return await self.async_step_enter_key()
        # The first packet often does not tell whether the blind is paired.
        info = async_last_service_info(self.hass, self._address, connectable=False)
        advertisement = info and decode_advertisement(
            info.service_data.get(SERVICE_DATA_UUID, b""), self._address
        )
        options = ["pair", "enter_key", "reset_help"]
        if advertisement:
            options.remove("reset_help" if not advertisement.paired else "pair")
        return self.async_show_menu(
            step_id="discovered",
            menu_options=options,
            description_placeholders={CONF_ADDRESS: self._address},
        )

    async def async_step_known_key_rejected(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose after the keys that were still known did not work."""
        return self.async_show_menu(
            step_id="known_key_rejected", menu_options=["enter_key", "reset_help"]
        )

    async def async_step_enter_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the key of a discovered blind."""
        assert self._address is not None
        address = self._address
        needs_key = self._known_keys_are_wrong or not await async_remembered_keys(
            self.hass, address
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            if result := await self._async_add(address, user_input, errors):
                return result
            if errors.get("base") == Result.RESET.value:
                return self._show_reset_help(Result.RESET.value)
            if errors.get("base") == Result.REJECTED.value and not user_input.get(
                CONF_KEY
            ):
                self._known_keys_are_wrong = True
                return await self.async_step_known_key_rejected()
        fields: dict[Any, Any] = {
            probatio.Required(
                CONF_NAME, default=self.context["title_placeholders"][CONF_NAME]
            ): TextSelector()
        }
        required = probatio.Required if needs_key else probatio.Optional
        fields[required(CONF_KEY)] = _KEY_SELECTOR
        fields[probatio.Required(CONF_CLOSE_DIRECTION, default=CLOSE_DOWN)] = (
            _DIRECTION_SELECTOR
        )
        return self.async_show_form(
            step_id="enter_key",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), _without_key(user_input)
            ),
            description_placeholders={CONF_ADDRESS: address},
            errors=errors,
        )

    async def _async_add(
        self, address: str, values: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Create the entry if a key works, or fill in the errors.

        Without a key, this tries those that Home Assistant still knows.
        """
        self._name = values[CONF_NAME].strip() or _default_name(address)
        self._direction = values[CONF_CLOSE_DIRECTION]
        try:
            if text := values.get(CONF_KEY):
                keys = [parse_key(text)]
            else:
                keys = await async_remembered_keys(self.hass, address)
        except ValueError:
            keys = []
        if not keys:
            errors[CONF_KEY] = "invalid_key"
        for key in keys:
            self._client = create_client(self.hass, self._name, address, key)
            result = await _async_try_key(self._client, self._name)
            if not isinstance(result, Result):
                blind = FoundBlind(address, self._name, key)
                return self._create_entry(blind, self._direction, result)
            errors["base"] = result.value
            if result is not Result.REJECTED:
                break
        return None

    def _create_entry(
        self, blind: FoundBlind, direction: str, state: BlindState
    ) -> ConfigFlowResult:
        self.hass.data.setdefault(DATA_FIRST_STATES, {})[blind.address] = state
        self._added_state = state
        return self.async_create_entry(
            title=blind.name,
            data={CONF_ADDRESS: blind.address, CONF_KEY: blind.key},
            options={
                CONF_OPEN_POSITION: DEFAULT_OPEN_POSITION,
                CONF_CLOSE_DIRECTION: direction,
            },
        )

    @override
    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go on with the calibration if the blind needs one."""
        if (
            self.source in (SOURCE_USER, SOURCE_BLUETOOTH)
            and self._added_state is not None
            and StatusFlag.CALIBRATED not in self._added_state.status
        ):
            try:
                flow = await self.hass.config_entries.options.async_init(
                    result["result"].entry_id, data=CALIBRATE
                )
            except Exception:
                # A repair issue asks for it as well.
                _LOGGER.exception("Could not start the calibration")
            else:
                # Otherwise, it has ended already, as the blind could not be loaded.
                if flow["type"] is FlowResultType.MENU:
                    result["next_flow"] = (FlowType.OPTIONS_FLOW, flow["flow_id"])
        return result

    # Pairing a blind that has no key, or that the user resets for this

    async def async_step_reset_help(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain how to reset a blind whose key is lost."""
        if user_input is None:
            return self._show_reset_help()
        if user_input[CONF_HAS_KEY]:
            return await self._async_ask_for_key()
        if self._address and configured_blind(self.hass, self._address):
            # Nobody else has this blind, and its key shows whether it was reset.
            return await self.async_step_pairing()
        self._shows_reset = False
        return await self.async_step_pair()

    async def async_step_reset_new(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain how to reset a blind while waiting for it.

        A blind reports a pulled cord as soon as it has been reset, but only for
        5 seconds, so we have to listen before the user starts.
        """
        if user_input is None:
            return self._show_reset_help()
        if user_input[CONF_HAS_KEY]:
            return await self._async_ask_for_key()
        self._shows_reset = True
        return await self.async_step_pair()

    def _show_reset_help(self, error: str | None = None) -> ConfigFlowResult:
        # With an error, the user has probably reset it already.
        is_new = not error and not (
            self._address and configured_blind(self.hass, self._address)
        )
        return self.async_show_form(
            step_id="reset_new" if is_new else "reset_help",
            data_schema=_RETRY_SCHEMA,
            errors={"base": error} if error else {},
        )

    async def _async_ask_for_key(self) -> ConfigFlowResult:
        """Return to where the user can enter a key or upload a backup."""
        self._shows_reset = False
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            if (entry := self._entry()) is None:
                return self.async_abort(reason="entry_removed")
            is_reauth = self.source == SOURCE_REAUTH
            return self._show_key_menu(
                "reauth_confirm" if is_reauth else "reconfigure", entry
            )
        if self._discovered is None:
            return await self.async_step_user()
        # Meanwhile, the user may have pulled the cord of another blind.
        self._address = self._discovered
        await self.async_set_unique_id(self._discovered, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        return await self.async_step_enter_key()

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait until the user pulls the cord, which shows which blind is meant."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_wait_for_pull(), "mysmartblinds wait for pull"
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action=(
                    "wait_for_reset" if self._shows_reset else "wait_for_pull"
                ),
                progress_task=self._task,
            )
        self._task = None
        return self.async_show_progress_done(next_step_id="pulled")

    async def _async_wait_for_pull(self) -> None:
        self._pulled = None
        self._is_pairing = False
        self._failure = Failure.UNKNOWN
        try:
            self._pulled = await async_wait_for_pull(self.hass, self._skipped)
            self._failure = None if self._pulled else Failure.NO_PULL
        except Exception:
            _LOGGER.exception("Could not wait for a blind")

    async def async_step_pulled(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go on with the blind that was found."""
        if self._pulled is None:
            return self._show_retry()
        address = self._pulled.address
        if entry := configured_blind(self.hass, address):
            self._address = address
            self._name = entry.title
            return await self.async_step_pairing()
        return await self.async_step_new_blind()

    async def async_step_new_blind(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a name, before changing anything on what may be a wrong blind."""
        assert self._pulled is not None
        address = self._pulled.address
        if self._address and self._name == _default_name(self._address):
            # This may be another blind than the one with that name.
            self._name = ""
        if user_input is not None:
            if user_input[CONF_OTHER_BLIND]:
                self._skipped.add(address)
                return await self.async_step_pair()
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            self._address = address
            self._name = user_input[CONF_NAME].strip() or _default_name(address)
            self._direction = user_input[CONF_CLOSE_DIRECTION]
            return await self.async_step_pairing()
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_NAME, default=self._name or _default_name(address)
                ): TextSelector(),
                probatio.Required(
                    CONF_CLOSE_DIRECTION, default=self._direction
                ): _DIRECTION_SELECTOR,
                probatio.Required(CONF_OTHER_BLIND, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="new_blind",
            data_schema=schema,
            description_placeholders={
                CONF_ADDRESS: address,
                "rssi": str(self._pulled.rssi),
            },
        )

    async def async_step_pairing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair the blind while showing progress."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_pair(), "mysmartblinds wait for pairing"
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="pairing",
                progress_action="pairing",
                description_placeholders={CONF_NAME: self._name},
                progress_task=self._task,
            )
        self._task = None
        return self.async_show_progress_done(next_step_id="paired")

    async def _async_pair(self) -> None:
        assert self._address is not None
        self._paired = None
        self._failure = Failure.UNKNOWN
        self._is_pairing = True
        try:
            self._paired = await async_pair(self.hass, self._name, self._address)
            self._failure = None
        except BlindUnknownKeyError:
            self._failure = Failure.UNKNOWN_KEY
        except BlindKeyNotSavedError:
            self._failure = Failure.NOT_SAVED
        except BlindConnectionError:
            self._failure = Failure.UNREACHABLE
        except BlindBusyError:
            self._failure = Failure.BUSY
        except BlindError as err:
            _LOGGER.debug("%s: could not be paired: %s", self._name, err)
        except Exception:
            _LOGGER.exception("%s: unexpected error", self._name)

    async def async_step_paired(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the blind, unless it has only got a new key."""
        assert self._address is not None
        if self._failure is Failure.UNKNOWN_KEY:
            return self._show_reset_help(self._failure)
        if self._paired is None:
            return self._show_retry()
        if configured_blind(self.hass, self._address):
            async_load_again(self.hass, self._address)
            calibrated = StatusFlag.CALIBRATED in self._paired.state.status
            return self.async_abort(
                reason="paired_again" if calibrated else "paired_not_calibrated",
                description_placeholders={CONF_NAME: self._name},
            )
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            return self.async_abort(reason="entry_removed")
        return self._create_entry(
            FoundBlind(self._address, self._name, self._paired.key),
            self._direction,
            self._paired.state,
        )

    async def async_step_pair_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Try again when the user is ready."""
        if user_input is None:
            return self._show_retry()
        if user_input[CONF_HAS_KEY]:
            return await self._async_ask_for_key()
        if self._is_pairing:
            return await self.async_step_pairing()
        return await self.async_step_pair()

    def _show_retry(self) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="pair_retry",
            data_schema=_RETRY_SCHEMA,
            errors={"base": self._failure or Failure.UNKNOWN},
        )


def _default_name(address: str) -> str:
    return f"Blind {address[-5:]}"


def _without_key(user_input: dict[str, Any] | None) -> dict[str, Any]:
    """Return what may be sent back to the browser."""
    return {k: v for k, v in (user_input or {}).items() if k != CONF_KEY}


# Steps of the calibration in their order. The names are also those of the menus.
_STEPS = {
    Position.CLOSED_UP: "closed_up",
    Position.CLOSED_DOWN: "closed_down",
    Position.OPEN: "slats_open",
}
_NEXT = {
    Position.CLOSED_UP: Position.CLOSED_DOWN,
    Position.CLOSED_DOWN: Position.OPEN,
    Position.OPEN: None,
}
_JOGS = ["up_a_lot", "up_a_little", "down_a_little", "down_a_lot"]


class BlindOptionsFlow(OptionsFlowWithReload):
    """Changes what Open and Close do, and calibrates the blind.

    The calibration must end with an abort. Creating an entry would replace the
    options, and reload the integration for nothing.
    """

    def __init__(self) -> None:
        """Start without a connection."""
        self._calibration: Calibration | None = None
        # The position that the user is setting. None means that all are done.
        self._position: Position | None = Position.CLOSED_UP
        self._task: asyncio.Task[None] | None = None
        self._result: ConfigFlowResult | None = None
        self._shown: tuple[str, list[str]] = ("", [])

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the choices, unless someone has started the calibration already."""
        if self.init_data == CALIBRATE:
            return await self.async_step_calibrate()
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "calibrate"]
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options."""
        if self.hass.config_entries.async_get_entry(self.handler) is None:
            return self.async_abort(reason="entry_removed")
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **user_input,
                    CONF_OPEN_POSITION: int(user_input[CONF_OPEN_POSITION]),
                }
            )
        schema = probatio.Schema(
            {
                # Further out, the slats count as closed.
                probatio.Required(CONF_OPEN_POSITION): NumberSelector(
                    NumberSelectorConfig(
                        min=10,
                        max=90,
                        step=1,
                        unit_of_measurement="%",
                        mode=NumberSelectorMode.SLIDER,
                    )
                ),
                probatio.Required(CONF_CLOSE_DIRECTION): _DIRECTION_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                schema, self.config_entry.options
            ),
        )

    # Calibration

    def _coordinator(self) -> BlindCoordinator | None:
        """Return the coordinator, unless the entry is gone or not loaded."""
        return loaded_coordinator(
            self.hass.config_entries.async_get_entry(self.handler)
        )

    async def async_step_calibrate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain what is going to happen. This does not connect yet."""
        if (coordinator := self._coordinator()) is None:
            return self.async_abort(reason="not_loaded")
        return self.async_show_menu(
            step_id="calibrate",
            menu_options=(
                ["adjust", "recalibrate"]
                if coordinator.data.is_calibrated
                else ["recalibrate"]
            ),
            description_placeholders={CONF_NAME: coordinator.name},
        )

    async def async_step_adjust(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Correct the positions that the blind has."""
        return self._start(from_scratch=False) or await self.async_step_connect()

    async def async_step_recalibrate(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace all positions."""
        return self._start(from_scratch=True) or await self.async_step_connect()

    def _start(self, *, from_scratch: bool) -> ConfigFlowResult | None:
        """Start from the first position, or return why that is not possible."""
        if (coordinator := self._coordinator()) is None:
            return self.async_abort(reason="not_loaded")
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            other: BlindCoordinator = entry.runtime_data
            if other is not coordinator and other.is_calibrating:
                # It takes one of the few connections, and nobody can be at two windows.
                return self.async_abort(
                    reason="other_calibration",
                    description_placeholders={CONF_NAME: other.name},
                )
        self._position = Position.CLOSED_UP
        self._calibration = coordinator.async_new_calibration(from_scratch=from_scratch)
        return None

    async def async_step_connect(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect while showing progress."""
        if self._task is None:
            self._task = self.hass.async_create_task(
                self._async_connect(), "mysmartblinds connect"
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="connect",
                progress_action="connect",
                progress_task=self._task,
            )
        self._task = None
        return self.async_show_progress_done(next_step_id="connected")

    async def _async_connect(self) -> None:
        async def connect(calibration: Calibration) -> None:
            await calibration.connect()
            await self._async_arrive(calibration)

        self._result = None
        self._result = await self._async_do(connect)

    async def async_step_connected(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the result of connecting."""
        result, self._result = self._result, None
        return result or self._show_position()

    async def _async_arrive(self, calibration: Calibration) -> None:
        """Turn the slats to the position that is next, if the blind knows it."""
        if self._position is Position.OPEN or (
            self._position is not None and not calibration.from_scratch
        ):
            await calibration.go_to(self._position)

    async def _async_do(
        self,
        action: Callable[[Calibration], Coroutine[Any, Any, ConfigFlowResult | None]],
    ) -> ConfigFlowResult:
        """Carry out a step, and show what comes next or what went wrong.

        Unless the step decides what comes next, that is the current position.
        """
        coordinator, calibration = self._coordinator(), self._calibration
        if (
            coordinator is None
            or calibration is None
            or coordinator.calibration is not calibration
        ):
            return self.async_abort(reason="calibration_ended")
        try:
            result = await coordinator.async_calibrate(action(calibration))
        except BlindBusyError:
            # Someone pressed twice. The first one goes on.
            return self._show_position()
        except BlindMovedError:
            return self._show_notice("moved_by_itself")
        except BlindMoveError:
            return self._show_notice("not_reached")
        except BlindLowVoltageError:
            return self.async_abort(reason="battery_low")
        except BlindUnsupportedError:
            return self.async_abort(reason="not_supported")
        except BlindAuthError:
            coordinator.async_key_rejected()
            return self.async_abort(reason="key_rejected")
        except BlindConnectionError as err:
            _LOGGER.debug("%s: calibration interrupted: %s", coordinator.name, err)
            return self._show("interrupted", ["resume", "stop_calibration"])
        except BlindError:
            # The library has logged the details.
            return self.async_abort(reason="unknown")
        return result or self._show_position()

    def _show_position(self) -> ConfigFlowResult:
        """Show the buttons for the current position."""
        if self._position is None:
            return self._show(
                "check",
                [
                    "test_closed_up",
                    "test_open",
                    "test_closed_down",
                    "adjust_again",
                    "finish",
                ],
            )
        name = _STEPS[self._position]
        options = [*_JOGS, f"save_{name}"]
        if self._position is Position.CLOSED_UP:
            options.append("wrong_way")
        return self._show(name, options)

    def _show_notice(self, step_id: str) -> ConfigFlowResult:
        return self._show(step_id, ["go_on"])

    def _show(self, step_id: str, options: list[str]) -> ConfigFlowResult:
        self._shown = step_id, options
        return self.async_show_menu(step_id=step_id, menu_options=options)

    async def _async_show_again(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the same buttons, for example after the page was loaded again."""
        return self._show(*self._shown)

    async_step_closed_up = _async_show_again
    async_step_closed_down = _async_show_again
    async_step_slats_open = _async_show_again
    async_step_check = _async_show_again
    async_step_check_direction = _async_show_again
    async_step_not_moved = _async_show_again
    async_step_moved_by_itself = _async_show_again
    async_step_not_reached = _async_show_again
    async_step_interrupted = _async_show_again
    async_step_started_over = _async_show_again

    async def async_step_go_on(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Return to the buttons."""
        return self._show_position()

    async def _async_jog(self, *, up: bool, large: bool) -> ConfigFlowResult:
        return await self._async_do(
            lambda calibration: calibration.jog(up=up, large=large)
        )

    async def async_step_up_a_lot(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn the room-side edge up."""
        return await self._async_jog(up=True, large=True)

    async def async_step_up_a_little(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn the room-side edge up a bit."""
        return await self._async_jog(up=True, large=False)

    async def async_step_down_a_little(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn the room-side edge down a bit."""
        return await self._async_jog(up=False, large=False)

    async def async_step_down_a_lot(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn the room-side edge down."""
        return await self._async_jog(up=False, large=True)

    async def async_step_wrong_way(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Swap the buttons for up and down."""
        assert self._calibration is not None
        self._calibration.turn_around()
        if self._calibration.from_scratch:
            return self._show_position()
        # The ends that the blind has are confused as well.
        self._calibration.start_over()
        return self._show_notice("started_over")

    async def _async_save(self, position: Position) -> ConfigFlowResult:
        if self._position is not position:
            # The user pressed twice, but has only seen the first position.
            return self._show_position()

        async def save(calibration: Calibration) -> ConfigFlowResult | None:
            result = await calibration.save(position)
            if result is SaveResult.NOT_MOVED:
                return self._show_notice("not_moved")
            if result is SaveResult.STARTED_OVER:
                self._position = Position.CLOSED_UP
                return self._show_notice("started_over")
            if result is SaveResult.CHECK_DIRECTION:
                return self._show(
                    "check_direction", ["direction_right", "direction_wrong"]
                )
            self._position = _NEXT[position]
            await self._async_arrive(calibration)
            return None

        return await self._async_do(save)

    async def async_step_save_closed_up(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save where the slats are closed with the room-side edge up."""
        return await self._async_save(Position.CLOSED_UP)

    async def async_step_save_closed_down(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save where the slats are closed with the room-side edge down."""
        return await self._async_save(Position.CLOSED_DOWN)

    async def async_step_save_slats_open(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save where the slats are open."""
        return await self._async_save(Position.OPEN)

    async def async_step_direction_right(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go on, as only the buttons were the wrong way round."""
        if self._shown[0] != "check_direction":
            # The user pressed twice.
            return self._show_position()
        assert self._calibration is not None
        self._calibration.turn_around()
        self._position = Position.OPEN
        self._show_position()
        return await self._async_do(self._async_arrive)

    async def async_step_direction_wrong(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start over, as both ends were confused."""
        if self._shown[0] != "check_direction":
            return self._show_position()
        assert self._calibration is not None
        self._calibration.start_over()
        self._position = Position.CLOSED_UP
        return self._show_position()

    async def _async_test(self, position: Position) -> ConfigFlowResult:
        return await self._async_do(lambda calibration: calibration.test(position))

    async def async_step_test_closed_up(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Close the slats upwards."""
        return await self._async_test(Position.CLOSED_UP)

    async def async_step_test_open(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Open the slats."""
        return await self._async_test(Position.OPEN)

    async def async_step_test_closed_down(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Close the slats downwards."""
        return await self._async_test(Position.CLOSED_DOWN)

    async def async_step_adjust_again(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go through the positions once more to correct them."""
        self._position = Position.CLOSED_UP
        assert self._calibration is not None
        self._calibration.adjust()
        return await self._async_do(self._async_arrive)

    async def async_step_resume(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go on with the same position."""
        return await self.async_step_connect()

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """End the calibration."""
        return self._end("calibrated")

    async def async_step_stop_calibration(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Give up."""
        return self._end("calibration_stopped")

    def _end(self, reason: str) -> ConfigFlowResult:
        self._release()
        if coordinator := self._coordinator():
            if not coordinator.data.is_calibrated:
                reason = "not_finished"
            # The blind may need its clock, or its settings after a reset.
            coordinator.async_check_in_background()
        return self.async_abort(reason=reason)

    @callback
    def _release(self) -> None:
        """Give the blind back, unless another dialog has taken over."""
        coordinator = self._coordinator()
        if (
            coordinator is not None
            and self._calibration is not None
            and coordinator.calibration is self._calibration
        ):
            coordinator.async_end_calibration()

    @callback
    @override
    def async_remove(self) -> None:
        """Stop when the dialog ends or is closed."""
        if self._task is not None:
            self._task.cancel()
        self._release()
