"""Keeps the state of one blind, with as few connections as possible."""

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
import logging
import math
import random
from typing import Any, override

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothCallbackReplay,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .blind.broadcast import BroadcastFilter
from .blind.calibration import Calibration
from .blind.client import (
    BACKGROUND_POLICY,
    LOW_BATTERY_POLICY,
    USER_POLICY,
    BlindClient,
    RetryPolicy,
)
from .blind.clock import (
    ClockUpdate,
    encode_location,
    is_due,
    is_trusted,
    make_location,
    next_offset_change,
    zone_rules,
)
from .blind.const import ENERGY_PROTOCOL, SERVICE_DATA_UUID, StatusFlag
from .blind.exceptions import (
    BlindAuthError,
    BlindBusyError,
    BlindConnectionError,
    BlindDataError,
    BlindError,
    BlindLowVoltageError,
    BlindMoveError,
    BlindNotCalibratedError,
    BlindSupersededError,
    BlindUnreachableError,
)
from .blind.models import BlindState, ClockResult, EnergyChange, ScheduleEvent
from .blind.settings import ENERGY, SCHEDULE, OldSettings, RecordType, Settings
from .blind.sync import SettingsAccess
from .const import (
    CHARGED_PERCENT,
    CHECK_INTERVAL,
    CLOCK_CHANGE_DELAY,
    CONF_KEY,
    DOMAIN,
    ISSUE_INTERVAL,
    KEY_REJECTED_RETRY,
    LOW_BATTERY_CHECK_INTERVAL,
    LOW_BATTERY_PERCENT,
    MAX_CONNECTIONS,
    MAX_UNREACHABLE_COMMANDS,
    PASSIVE_AFTER,
    POSTPONED_DELAY,
    RESTART_DELAY,
    RESTART_GRACE,
    RETRY_DELAYS,
    SCAN_DURATION,
    SCAN_INTERVAL,
    STARTUP_DELAY,
    WEAK_SIGNAL_AFTER,
)
from .keys import async_remembered_keys
from .models import BlindData, ClockRecord

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
SAVE_DELAY = 30
# Pairing should not be interrupted, but unloading cannot wait for it forever.
PAIRING_STOP_TIMEOUT = 15
# A difference like this comes from correcting our clock, not from drift.
CLOCK_JUMP = timedelta(minutes=2)

DATA_LIMITER: HassKey[asyncio.Semaphore] = HassKey(f"{DOMAIN}_limiter")
# States read while adding a blind, so that setup need not connect again.
DATA_FIRST_STATES: HassKey[dict[str, BlindState]] = HassKey(f"{DOMAIN}_first_states")

# When the clock of each blind was set, on both of our own clocks.
DATA_CLOCKS_SET: HassKey[dict[str, tuple[datetime, float]]] = HassKey(
    f"{DOMAIN}_clocks_set"
)

# Blinds that are being paired at the moment.
DATA_PAIRINGS: HassKey[dict[str, asyncio.Task[Any]]] = HassKey(f"{DOMAIN}_pairings")

type BlindConfigEntry = ConfigEntry[BlindCoordinator]

_ERROR_KEYS: tuple[tuple[type[BlindError], str], ...] = (
    (BlindAuthError, "key_rejected"),
    (BlindBusyError, "being_calibrated"),
    (BlindNotCalibratedError, "not_calibrated"),
    (BlindLowVoltageError, "low_voltage"),
    (BlindMoveError, "move_failed"),
    (BlindConnectionError, "unreachable"),
)
_SETTINGS_ERROR_KEYS: tuple[tuple[type[BlindError], str], ...] = (
    (BlindUnreachableError, "unreachable"),
    (BlindConnectionError, "not_saved"),
    (BlindDataError, "not_saved"),
    *_ERROR_KEYS,
)


def create_client(
    hass: HomeAssistant, name: str, address: str, key: str | None
) -> BlindClient:
    """Create a client. Raises BlindValueError or ValueError for an invalid key.

    Pairing needs none.
    """
    return BlindClient(
        # The name appears in logs, where the address does not belong.
        name,
        None if key is None else bytes.fromhex(key),
        lambda: bluetooth.async_ble_device_from_address(
            hass, address, connectable=True
        ),
        hass.data.setdefault(DATA_LIMITER, asyncio.Semaphore(MAX_CONNECTIONS)),
    )


def storage(hass: HomeAssistant, entry: BlindConfigEntry) -> Store[dict[str, Any]]:
    """Return where the state of a blind is stored."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")


def is_scanned_actively(hass: HomeAssistant, info: BluetoothServiceInfoBleak) -> bool:
    """Return whether the scanner that heard this asks blinds for more."""
    scanner = bluetooth.async_scanner_by_source(hass, info.source)
    return scanner is not None and scanner.current_mode is BluetoothScanningMode.ACTIVE


async def _join[T](task: asyncio.Task[T]) -> T:
    """Wait for a task. Unlike awaiting it, this does not cancel it for others."""
    await asyncio.wait({task})
    return task.result()


class BlindCoordinator(DataUpdateCoordinator[BlindData]):
    """Combines broadcasts, commands and rare checks into one state."""

    config_entry: BlindConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BlindConfigEntry) -> None:
        """Create the coordinator without connecting."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title)
        self.address: str = entry.data[CONF_ADDRESS]
        self.client = create_client(
            hass, entry.title, self.address, entry.data[CONF_KEY]
        )
        self.data = BlindData()
        # Where the blind is going, while a command is running.
        self.target: int | None = None
        self._command: object | None = None
        self.calibration: Calibration | None = None
        self._store = storage(hass, entry)
        self._broadcasts = BroadcastFilter(self.address)
        self._heard = False
        self._running = 0
        self._failures = 0
        self._stopped = False
        self._check: asyncio.Task[ClockResult | None] | None = None
        # Commands in a row that did not reach the blind.
        self.unreachable_commands = 0
        # Since when the blind has been heard without revealing its angle.
        self._no_angle_since: float | None = None
        self._angle_heard = False
        # Not stored in this object, or reloading would hide a corrected clock.
        self._clocks_set = hass.data.setdefault(DATA_CLOCKS_SET, {})
        self.last_error: str | None = None
        # When the blind seemed to have restarted, if that was in this run.
        self._restarted_at = -math.inf
        # Checks in a row that left the clock of the blind stopped.
        self._clock_failures = 0
        # Changes that can still join the ones that are about to be written.
        self._energy_change: dict[str, Any] | None = None
        self._energy_task: asyncio.Task[None] | None = None
        self._settings_access = SettingsAccess(
            load=lambda: self.data.settings,
            save=self._save_settings,
            clock=self.clock_update,
            clock_written=self._clock_written,
            has_energy=lambda: self.has_energy_savings,
        )

    # Starting and stopping. Neither may fail, and neither connects.

    async def async_load(self) -> None:
        """Load what was known before the restart."""
        try:
            if stored := await self._store.async_load():
                self.data = BlindData.from_dict(stored)
        except Exception:
            _LOGGER.exception("%s: ignoring damaged stored data", self.name)
        first_states = self.hass.data.get(DATA_FIRST_STATES, {})
        if state := first_states.pop(self.address, None):
            # The blind is new or has a new key, so it may have been reset.
            self.data = replace(self.data, clock=ClockRecord(), settings=Settings())
            self.data = self.data.merge(state)
            self._save()
        self.update_interval = self._time_until_first_check()
        if state is not None and not self.data.clock_runs:
            # Its schedule and energy savings do nothing until then.
            self.update_interval = timedelta(seconds=random.uniform(*STARTUP_DELAY))
        self._async_update_issues()

    def _time_until_first_check(self) -> timedelta:
        """Count from the last contact, not from the restart."""
        interval = self._regular_interval()
        since = self.data.last_contact
        earliest = timedelta(seconds=random.uniform(*STARTUP_DELAY))
        if self.data.failed_at and (self.data.key_rejected or self._battery_is_low):
            # Restarting must not cut this long wait short.
            interval = KEY_REJECTED_RETRY
            since = self.data.failed_at
        elif self.data.restarted:
            return earliest
        if since is None:
            return earliest
        elapsed = dt_util.utcnow() - since
        # A clock that was wrong must not postpone the check.
        return self._until_clocks_change(
            min(max(interval - elapsed, earliest), interval)
        )

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start listening to broadcasts."""
        self._heard = bluetooth.async_address_present(
            self.hass, self.address, connectable=False
        )
        cancels = [
            bluetooth.async_register_advertisement_callback(
                self.hass, self._async_on_packet, self.address
            ),
            # This one only asks for regular active scans, which reveal the angle.
            bluetooth.async_register_callback(
                self.hass,
                lambda _info, _change: None,
                BluetoothCallbackMatcher(address=self.address, connectable=False),
                BluetoothScanningMode.ACTIVE,
                scan_interval=SCAN_INTERVAL,
                scan_duration=SCAN_DURATION,
                replay=BluetoothCallbackReplay.DISABLED,
            ),
            bluetooth.async_track_unavailable(
                self.hass, self._async_on_silence, self.address, connectable=False
            ),
            async_track_time_interval(
                self.hass,
                self._async_update_signal_issues,
                ISSUE_INTERVAL,
                cancel_on_shutdown=True,
            ),
        ]

        @callback
        def stop() -> None:
            for cancel in cancels:
                cancel()

        return stop

    async def async_stop(self) -> None:
        """Disconnect and save. Never raises, or unloading would need a restart."""
        self._stopped = True
        try:
            self.async_end_calibration()
            if pairing := self.hass.data.get(DATA_PAIRINGS, {}).get(self.address):
                await asyncio.wait({pairing}, timeout=PAIRING_STOP_TIMEOUT)
            await self.client.close()
            await self._store.async_save(self.data.as_dict())
        except Exception:
            _LOGGER.exception("%s: could not stop cleanly", self.name)

    # Broadcasts

    @property
    def reachable(self) -> bool:
        """Return whether the blind is heard. It is silent while connected."""
        return self._heard or self._running > 0 or self.is_calibrating

    @callback
    def _async_on_packet(self, info: BluetoothServiceInfoBleak) -> None:
        """Handle every packet, up to 25 a second."""
        changed = not self._heard
        self._heard = True
        if self._no_angle_since is None:
            self._no_angle_since = self.hass.loop.time()
        # A packet from before a connection says nothing about its result.
        if not self._running and not self.is_calibrating:
            advertisement = self._broadcasts.fresh(
                info.source,
                info.time,
                info.service_data.get(SERVICE_DATA_UUID),
                info.raw,
                info.raw is None and is_scanned_actively(self.hass, info),
                self.data.angle,
            )
            if advertisement and (angle := advertisement.angle) is not None:
                self._no_angle_since = None
                self._angle_heard = True
                if angle != self.data.angle:
                    self._set_angle(angle)
                    changed = True
        if changed:
            self.async_update_listeners()

    @callback
    def _async_on_silence(self, _: BluetoothServiceInfoBleak) -> None:
        self._heard = False
        self._no_angle_since = None
        self.async_update_listeners()

    # Connections

    async def async_move(self, angle: int) -> None:
        """Move the blind and wait until it stops."""
        self.target = angle
        command = self._command = object()
        self.async_update_listeners()
        try:
            state = await self._async_connect(
                lambda policy: self.client.move(angle, policy)
            )
            if self._command is command:
                # Clear it first, or the result would look like another move.
                self.target = None
            self._async_contacted(state)
        except BlindSupersededError:
            return
        except BlindError as err:
            if self._command is command:
                self.target = None
            raise self._error(err) from err
        finally:
            if self._command is command:
                self.target = None
                self._async_check_soon()
                self.async_update_listeners()

    @callback
    def async_use_key(self, key: str, state: BlindState) -> None:
        """Go on with a new key, which has just been used to read this state.

        Reloading instead would cancel commands that are waiting.
        """
        self.client.replace_key(bytes.fromhex(key))
        if key != self.config_entry.data[CONF_KEY]:
            self._async_forget_settings()
            self._async_save_key(key)
            # It was reset, so a missing calibration is not just a restart.
            status = (self.data.status or 0) & ~StatusFlag.CALIBRATED
            self.data = replace(self.data, status=int(status))
        # The state came from another client.
        self._broadcasts.interrupt()
        self._async_contacted(state)

    @callback
    def _async_forget_settings(self) -> None:
        """Forget them, because a blind with a new key has been reset.

        Whoever did that may not want its settings back.
        """
        self.data = replace(self.data, clock=ClockRecord(), settings=Settings())

    @callback
    def _async_save_key(self, key: str) -> None:
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, CONF_KEY: key}
        )

    async def async_identify(self) -> None:
        """Make the blind identify itself."""
        try:
            state = await self._async_connect(self.client.identify)
        except BlindError as err:
            raise self._error(err) from err
        self._async_contacted(state)

    @property
    def is_checking(self) -> bool:
        """Return whether a check that others can join is running."""
        return self._check is not None and not self._check.done()

    async def async_check(self) -> ClockResult | None:
        """Read the blind now, because the user asked for it.

        Requests at the same time share the result, even if it is an error.
        Otherwise, updating all entities of a missing blind would take ages.
        """
        if self._check is None or self._check.done():
            self._check = self._start(self._async_check_now(), "check")
        return await _join(self._check)

    def _start[T](self, coro: Coroutine[Any, Any, T], what: str) -> asyncio.Task[T]:
        """Start something that goes on even if whoever asked for it is gone."""
        task = self.hass.async_create_task(coro, f"{DOMAIN} {what}")
        # Nobody may be left to notice an error.
        task.add_done_callback(
            lambda task: None if task.cancelled() else task.exception()
        )
        return task

    async def _async_check_now(self) -> ClockResult | None:
        try:
            state = await self._async_read()
        except BlindError as err:
            raise self._error(err) from err
        self._async_contacted(state)
        return state.clock

    async def _async_read(self, policy: RetryPolicy | None = None) -> BlindState:
        """Read the blind, and put its clock and settings in order."""
        return await self._async_connect(
            lambda default: self.client.read(
                policy or default,
                details=self.data.version is None,
                settings=self._settings_access,
            )
        )

    @override
    async def _async_update_data(self) -> BlindData:
        """Read the blind on schedule."""
        try:
            state = await self._async_read(BACKGROUND_POLICY)
        except BlindBusyError:
            self.update_interval = RETRY_DELAYS[0]
            return self.data
        except BlindAuthError as err:
            self.async_key_rejected()
            self.last_error = type(err).__name__
            self.update_interval = self._check_interval()
            # ConfigEntryAuthFailed would end all checks, even after a glitch.
            raise UpdateFailed(
                str(err), retry_after=KEY_REJECTED_RETRY.total_seconds()
            ) from err
        except BlindError as err:
            self.last_error = type(err).__name__
            if not self._stopped:
                # Otherwise it was unloading that ended the check.
                self.data = replace(self.data, failed_at=dt_util.utcnow())
                self._save()
            delay = RETRY_DELAYS[min(self._failures, len(RETRY_DELAYS) - 1)]
            self._failures += 1
            self.update_interval = self._check_interval()
            if self._battery_is_low:
                delay = max(delay, LOW_BATTERY_CHECK_INTERVAL)
            failure = (
                UpdateFailedUnreachable
                if isinstance(err, BlindConnectionError)
                else UpdateFailed
            )
            raise failure(str(err), retry_after=delay.total_seconds()) from err
        self._update_from(state)
        return self.data

    async def _async_connect(
        self, operation: Callable[[RetryPolicy], Coroutine[Any, Any, BlindState]]
    ) -> BlindState:
        self._running += 1
        policy = LOW_BATTERY_POLICY if self._battery_is_low else USER_POLICY
        try:
            used_key = self.client.key
            try:
                return await operation(policy)
            except BlindAuthError as err:
                return await self._async_try_other_key(
                    lambda: operation(policy), used_key, err
                )
        finally:
            self._running -= 1
            self._broadcasts.interrupt()
            if not self.reachable:
                # It went silent meanwhile, which repeated failures do not report.
                self.async_update_listeners()

    async def _async_try_other_key(
        self,
        operation: Callable[[], Coroutine[Any, Any, BlindState]],
        rejected: bytes | None,
        error: BlindAuthError,
    ) -> BlindState:
        """Try the other keys that are known, or raise the error.

        If Home Assistant stops right after pairing, only the one that was saved last
        is up to date.
        """
        known = [
            self.config_entry.data[CONF_KEY],
            *await async_remembered_keys(self.hass, self.address),
        ]
        for text in dict.fromkeys(known):
            if self.client.key != rejected:
                # Pairing has found out the right one meanwhile.
                break
            key = bytes.fromhex(text)
            if key == rejected or error.was_reset or self._stopped:
                continue
            clock, settings = self.data.clock, self.data.settings
            self.client.replace_key(key)
            self._async_forget_settings()
            try:
                state = await operation()
            except BlindError as err:
                if self.client.key == key and rejected is not None:
                    self.client.replace_key(rejected)
                    self.data = replace(self.data, clock=clock, settings=settings)
                if isinstance(err, BlindAuthError):
                    continue
                # This says nothing about the key, so the next command tries it again.
                raise
            self._async_save_key(text)
            return state
        if self.client.key != rejected and not self._stopped:
            return await operation()
        raise error

    @callback
    def _async_check_soon(self) -> None:
        """Bring the next check forward if nobody knows where the blind stopped.

        Until then, its broadcasts may show the requested angle instead.
        """
        if (
            self.client.has_unconfirmed_move
            and not self._battery_is_low
            and not self.data.key_rejected
            # Commands that keep failing must not postpone the check forever.
            and (self.update_interval or CHECK_INTERVAL) > RETRY_DELAYS[0]
        ):
            self.update_interval = RETRY_DELAYS[0]
            if self._listeners:
                self._schedule_refresh()

    @callback
    def _async_contacted(self, state: BlindState) -> None:
        """Use the result of a command, which also replaces the next check."""
        waited_a_day = self._battery_is_low or self.data.key_rejected
        clock_ran = self.data.clock_runs
        self._update_from(state)
        if (
            state.clock is None
            and clock_ran
            and not self.data.restarted
            and not self.data.clock_runs
            and not self._battery_is_low
            and self._clock_is_due()
        ):
            # The blind was reset, so its schedule stands still until then.
            self.update_interval = RETRY_DELAYS[0]
        elif (
            state.clock is None
            and not self.data.restarted
            and self._listeners
            and self._clock_is_due()
            # The next check may be a day away for a reason that is gone.
            and (self._battery_is_low or not waited_a_day)
        ):
            # Frequent moves must not postpone setting the clock forever.
            self.last_update_success = True
            self.async_update_listeners()
            return
        self.async_set_updated_data(self.data)

    def _update_from(self, state: BlindState) -> None:
        known_version = self.data.version
        restarted = self._looks_restarted(state)
        if restarted:
            _LOGGER.debug("%s: has probably just restarted", self.name)
            state = replace(state, status=state.status | StatusFlag.CALIBRATED)
        self.data = replace(self.data.merge(state), restarted=restarted)
        self._failures = 0
        self.unreachable_commands = 0
        self.last_error = None
        self.update_interval = self._interval_after(state)
        self._save()
        self._async_update_issues()
        if self.address not in self.hass.data.get(DATA_PAIRINGS, {}):
            # The key works after all. While pairing, the dialog ends itself.
            for flow in list(
                self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
            ):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
        if (version := self.data.version) and version != known_version:
            registry = dr.async_get(self.hass)
            if device := registry.async_get_device_by_connection(
                (dr.CONNECTION_BLUETOOTH, self.address), self.config_entry.entry_id
            ):
                registry.async_update_device(
                    device.id,
                    sw_version=version.motor_firmware,
                    hw_version=str(version.hardware),
                )

    def _looks_restarted(self, state: BlindState) -> bool:
        """Return whether the blind may not have loaded its positions yet.

        It has no clock then either, until it is set. Losing its positions for good
        looks the same, so only a contact some time later can tell.
        """
        if (
            self.data.status is None
            or not self.data.is_calibrated
            or state.status & StatusFlag.CALIBRATED
        ):
            return False
        now = self.hass.loop.time()
        if self.data.restarted:
            return now - self._restarted_at < RESTART_GRACE
        if state.status & StatusFlag.CLOCK_VALID:
            return False
        self._restarted_at = now
        return True

    @callback
    def async_key_rejected(self) -> None:
        """Ask the user for a new key."""
        if self._stopped:
            return
        self.data = replace(self.data, key_rejected=True, failed_at=dt_util.utcnow())
        self._save()
        # This does nothing if the user has been asked already.
        self.config_entry.async_start_reauth(self.hass)

    # Calibration

    @property
    def is_calibrating(self) -> bool:
        """Return whether a dialog keeps the connection to itself."""
        return self.client.held

    @callback
    def async_new_calibration(self, *, from_scratch: bool) -> Calibration:
        """Prepare a calibration, which replaces the one of any other dialog."""
        self.async_end_calibration()
        self.calibration = Calibration(
            self.name,
            self.client,
            from_scratch=from_scratch,
            before_clearing=self._async_before_clearing,
            on_release=self._async_after_calibration,
        )
        return self.calibration

    async def async_calibrate[T](self, step: Coroutine[Any, Any, T]) -> T:
        """Carry out a step to its end, even if the browser has been closed."""
        return await _join(self._start(step, "calibration"))

    @callback
    def async_end_calibration(self) -> None:
        """Give the blind back. This does nothing if nobody calibrates it."""
        calibration, self.calibration = self.calibration, None
        if calibration is not None:
            calibration.close()

    async def _async_before_clearing(self) -> None:
        """Remember that the blind needs a calibration, even after a crash."""
        status = (self.data.status or 0) & ~StatusFlag.CALIBRATED
        self.data = replace(self.data, status=int(status))
        await self._store.async_save(self.data.as_dict())
        self.async_update_listeners()

    @callback
    def _async_after_calibration(self, state: BlindState) -> None:
        self._broadcasts.interrupt()
        if self._stopped:
            # This is saved right after that.
            self.data = self.data.merge(state) if state.status else self.data
            return
        if state.status:
            self._async_contacted(state)
        else:
            self.async_update_listeners()

    @callback
    def async_check_in_background(self) -> None:
        """Set the clock and read everything, without anyone waiting for it."""

        async def check() -> None:
            # If this fails, the next check does it.
            with suppress(HomeAssistantError):
                await self.async_check()

        self.config_entry.async_create_background_task(
            self.hass, check(), f"{DOMAIN} check"
        )

    def _interval_after(self, state: BlindState) -> timedelta:
        """Return when to check next, which is soon if the clock still has to be set."""
        if self.data.restarted:
            return RESTART_DELAY
        interval = self._check_interval()
        if state.clock is None or self._battery_is_low:
            return interval
        if state.clock is ClockResult.POSTPONED:
            return POSTPONED_DELAY
        if state.status & StatusFlag.CLOCK_VALID or (
            state.clock is not ClockResult.WRITTEN
            and (self.data.settings.question or self.clock_update() is None)
        ):
            self._clock_failures = 0
            return interval
        # Without a clock, its schedule stands still. If it was set just now, the
        # blind has not measured anything yet.
        delay = RETRY_DELAYS[min(self._clock_failures, len(RETRY_DELAYS) - 1)]
        self._clock_failures += 1
        return delay

    # Settings that are stored on the blind

    @property
    def has_energy_savings(self) -> bool:
        """Return whether the blind is recent enough, or may be."""
        version = self.data.version
        return version is None or version.protocol >= ENERGY_PROTOCOL

    async def async_set_schedule(self, events: Iterable[ScheduleEvent]) -> None:
        """Replace the schedule. This goes on even if the caller is gone."""
        await _join(self._start(self._async_set_schedule_now(events), "schedule"))

    async def _async_set_schedule_now(self, events: Iterable[ScheduleEvent]) -> None:
        await self._async_change_settings(
            lambda policy: self.client.write_schedule(
                events, self._settings_access, policy
            ),
            SCHEDULE,
        )

    async def async_change_energy(self, **change: Any) -> None:
        """Change energy savings.

        Changes that arrive before the blind is connected are written together.
        """
        if self._energy_change is None or self._energy_task is None:
            self._energy_change = change
            self._energy_task = self._start(
                self._async_change_energy_now(change), "energy savings"
            )
        else:
            self._energy_change.update(change)
        await _join(self._energy_task)

    async def _async_change_energy_now(self, change: dict[str, Any]) -> None:
        def take() -> EnergyChange:
            self._energy_change = None
            return EnergyChange(**change)

        was_on = self._saves_energy
        try:
            await self._async_change_settings(
                lambda policy: self.client.change_energy(
                    take, self._settings_access, policy
                ),
                ENERGY,
            )
        finally:
            if self._energy_change is change:
                # It failed before that.
                self._energy_change = None
        if was_on and "enabled" not in change and not self._saves_energy:
            # Old settings must not start by themselves, but the user has to know.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="saved_but_off",
                translation_placeholders={"name": self.name},
            )

    @property
    def _saves_energy(self) -> bool:
        return (energy := self.data.energy) is not None and energy.enabled

    async def _async_change_settings(
        self,
        operation: Callable[[RetryPolicy], Coroutine[Any, Any, BlindState]],
        kind: RecordType,
    ) -> None:
        try:
            state = await self._async_connect(operation)
        except BlindError as err:
            raise self._error(err, _SETTINGS_ERROR_KEYS) from err
        self._async_contacted(state)
        saved = self.data.settings.get(kind).ours
        if self.data.clock_runs or saved is None or not kind.is_active(saved):
            return
        if state.clock is ClockResult.BLOCKED:
            key = "saved_question"
        elif self.clock_update() is None:
            key = "saved_no_time"
        else:
            key = "saved_no_clock"
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"name": self.name},
        )

    def _save_settings(self, settings: Settings) -> None:
        """Remember the settings, without telling anyone about intermediate steps."""
        if settings != self.data.settings:
            self.data = replace(self.data, settings=settings)
            self._save()

    def _clock_written(self, clock: ClockUpdate) -> None:
        set_at = dt_util.utcnow()
        self._clocks_set[self.config_entry.entry_id] = (set_at, self.hass.loop.time())
        self.data = replace(
            self.data, clock=ClockRecord(set_at=set_at, location=clock.location.hex())
        )
        self._save()

    def clock_update(self) -> ClockUpdate | None:
        """Return what to set the clock to, or None if we do not know that."""
        config = self.hass.config
        now = dt_util.now()
        has_coordinates = (config.latitude, config.longitude) != (0, 0)
        if not is_trusted(now, self.data.last_contact) or (
            # Nobody has told Home Assistant where it is.
            not has_coordinates and config.time_zone == "UTC"
        ):
            return None
        try:
            rules = zone_rules(dt_util.get_default_time_zone(), now)
            location = encode_location(
                make_location(config.latitude, config.longitude, rules)
            )
        except BlindError as err:
            _LOGGER.debug("%s: not setting the clock: %s", self.name, err)
            return None
        record = self.data.clock
        return ClockUpdate(
            now=dt_util.now,
            standard_offset=rules.standard_offset,
            location=location,
            has_coordinates=has_coordinates,
            due=self._our_clock_jumped()
            or is_due(
                now,
                record.set_at,
                location,
                bytes.fromhex(record.location) if record.location else None,
            ),
        )

    def _our_clock_jumped(self) -> bool:
        """Return whether our clock was corrected since setting the blind's."""
        clock_set = self._clocks_set.get(self.config_entry.entry_id)
        if clock_set is None:
            return False
        set_at, started = clock_set
        elapsed = timedelta(seconds=self.hass.loop.time() - started)
        return abs(dt_util.utcnow() - set_at - elapsed) > CLOCK_JUMP

    def _clock_is_due(self) -> bool:
        """Return whether the next check would set the clock."""
        clock = self.clock_update()
        if clock is None:
            return False
        if self.data.clock_runs:
            return clock.due
        return not self.data.settings.question

    @callback
    def async_decide_old_settings(self, answer: OldSettings) -> None:
        """Remember the user's decision, and carry it out right away if possible."""
        if not self.data.settings.question:
            # It has been settled while the dialog was open.
            return
        self._save_settings(self.data.settings.answered(answer))
        self._async_update_issues()
        self.async_update_listeners()

        joins = self.is_checking

        async def check() -> None:
            # If this fails, the next check does it.
            with suppress(HomeAssistantError):
                await self.async_check()
                if joins and self.data.settings.has_answer:
                    # That check began before the answer.
                    await self.async_check()

        self.config_entry.async_create_background_task(
            self.hass, check(), f"{DOMAIN} old settings"
        )

    # Repair issues

    @callback
    def _async_update_issues(self) -> None:
        """Report what the user has to do, as far as it follows from the state."""
        sensors = self.data.sensors
        percent = None if sensors is None else sensors.battery_percent
        if self._battery_is_low:
            self._async_set_issue("low_battery", True)
        elif percent is not None and percent >= CHARGED_PERCENT:
            self._async_set_issue("low_battery", False)
        # Issues are deleted only when they are solved, as opposed to unknown.
        # Otherwise, a restart would bring back those that the user ignores.
        settings = self.data.settings
        if settings.question:
            self._async_set_issue("old_settings", True, fixable=True)
        elif settings.clock_known or settings.schedule.latest is not None:
            self._async_set_issue("old_settings", False)
        if self.data.status is not None:
            self._async_set_issue(
                "not_calibrated", not self.data.is_calibrated, fixable=True
            )
        self._async_update_signal_issues()

    @callback
    def _async_update_signal_issues(self, _: datetime | None = None) -> None:
        silent = 0.0
        if self._no_angle_since is not None:
            silent = self.hass.loop.time() - self._no_angle_since
        if silent >= PASSIVE_AFTER:
            self._angle_heard = False
        passive = self._passive_scanners()
        if passive and silent >= PASSIVE_AFTER:
            self._async_set_issue("passive_scanner", True, scanner=", ".join(passive))
        elif self._angle_heard or passive == []:
            self._async_set_issue("passive_scanner", False)
        if self._battery_is_low or (passive and silent >= PASSIVE_AFTER):
            # That advice comes first.
            self._async_set_issue("weak_signal", False)
        elif (
            self.unreachable_commands >= MAX_UNREACHABLE_COMMANDS
            or silent >= WEAK_SIGNAL_AFTER
        ):
            self._async_set_issue("weak_signal", True)
        elif self._angle_heard and not self.unreachable_commands:
            self._async_set_issue("weak_signal", False)

    def _passive_scanners(self) -> list[str] | None:
        """Return the scanners that hear the blind, if all of them are passive.

        None means that no scanner hears it.
        """
        scanners = [
            device.scanner
            for device in bluetooth.async_scanner_devices_by_address(
                self.hass, self.address, connectable=False
            )
        ]
        if not scanners:
            return None
        # Automatic ones are also passive most of the time, but only for now.
        if any(
            scanner.requested_mode is not BluetoothScanningMode.PASSIVE
            for scanner in scanners
        ):
            return []
        return sorted(
            # Some are only known by their address.
            "Bluetooth" if scanner.adapter == scanner.source else scanner.adapter
            for scanner in scanners
        )

    @callback
    def _async_set_issue(
        self, kind: str, active: bool, *, fixable: bool = False, **placeholders: str
    ) -> None:
        entry = self.config_entry
        if self._stopped or not self.hass.config_entries.async_get_entry(
            entry.entry_id
        ):
            # An issue of a removed entry would raise an error.
            return
        issue_id = f"{kind}_{entry.entry_id}"
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry.entry_id,
            data={"entry_id": entry.entry_id},
            is_fixable=fixable,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
            translation_placeholders={"name": entry.title, **placeholders},
        )

    # State

    @property
    def _battery_is_low(self) -> bool:
        if (self.data.status or 0) & StatusFlag.LOW_VOLTAGE_LOCKOUT:
            return True
        sensors = self.data.sensors
        return (
            sensors is not None
            and sensors.battery_percent is not None
            and sensors.battery_percent <= LOW_BATTERY_PERCENT
        )

    def _regular_interval(self) -> timedelta:
        return LOW_BATTERY_CHECK_INTERVAL if self._battery_is_low else CHECK_INTERVAL

    def _check_interval(self) -> timedelta:
        return self._until_clocks_change(self._regular_interval())

    def _until_clocks_change(self, interval: timedelta) -> timedelta:
        """Shorten an interval if the clocks change before that.

        Until its clock is set again, a blind runs its schedule an hour off. If that
        happens in the hour between the two times, it skips the event.
        """
        now = dt_util.utcnow()
        change = next_offset_change(dt_util.get_default_time_zone(), now, interval)
        if change is None:
            return interval
        return change - now + timedelta(seconds=random.uniform(*CLOCK_CHANGE_DELAY))

    def _set_angle(self, angle: int) -> None:
        self.data = self.data.with_angle(angle)
        self._save()

    def _save(self) -> None:
        if self._stopped:
            # A late save would bring back the file of a removed blind.
            return
        self._store.async_delay_save(lambda: self.data.as_dict(), SAVE_DELAY)

    def _error(
        self,
        err: BlindError,
        keys: tuple[tuple[type[BlindError], str], ...] = _ERROR_KEYS,
    ) -> HomeAssistantError:
        """Turn an error into one that tells the user what to do."""
        if err.state is not None:
            self._async_contacted(err.state)
        else:
            # It may have failed after reading or writing some settings.
            self._async_update_issues()
            self.async_update_listeners()
        self.last_error = type(err).__name__
        if isinstance(err, BlindAuthError):
            self.async_key_rejected()
        elif isinstance(err, BlindConnectionError):
            self.unreachable_commands += 1
            self._async_update_signal_issues()
        key = next((key for kind, key in keys if isinstance(err, kind)), "unexpected")
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={
                "name": self.name,
                # The messages end the sentence themselves.
                "error": str(err).rstrip("."),
            },
        )
