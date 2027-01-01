"""Finds the blind whose cord was pulled, and pairs blinds.

Pairing goes on even if the dialog is closed. A blind that was told to use a key
keeps it, so Home Assistant has to finish and remember that.
"""

import asyncio
from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
import logging

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    MONOTONIC_TIME,
    BluetoothCallbackMatcher,
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .blind.broadcast import BroadcastFilter
from .blind.const import LOCAL_NAME, SERVICE_DATA_UUID, SERVICE_UUID
from .blind.models import BlindState
from .const import CONF_KEY, DOMAIN
from .coordinator import (
    DATA_FIRST_STATES,
    DATA_PAIRINGS,
    BlindConfigEntry,
    BlindCoordinator,
    create_client,
)
from .keys import async_remembered_keys, async_save_new_key, is_key

_LOGGER = logging.getLogger(__name__)

PULL_TIMEOUT = 5 * 60
# How long a dialog has to show its result, before a reload closes it.
RELOAD_DELAY = 10
SCAN_SECONDS = 10


@dataclass(frozen=True, slots=True)
class PairedBlind:
    """A blind that has proven that it knows this key."""

    key: str
    state: BlindState


def configured_blind(hass: HomeAssistant, address: str) -> BlindConfigEntry | None:
    """Return the entry of a blind, unless the user has only ignored it."""
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, address)
    return None if entry is None or entry.source == SOURCE_IGNORE else entry


def loaded_coordinator(entry: BlindConfigEntry | None) -> BlindCoordinator | None:
    """Return the coordinator of an entry if it is running."""
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        return None
    return entry.runtime_data


async def async_wait_for_pull(
    hass: HomeAssistant, skipped: Collection[str]
) -> BluetoothServiceInfoBleak | None:
    """Return the first blind whose cord is pulled, or None if nobody does that.

    A blind that has a key does not tell that its cord was pulled. The others do,
    but only for 5 seconds, and only to active scanners.
    """
    pulled: asyncio.Future[BluetoothServiceInfoBleak] = hass.loop.create_future()
    started = MONOTONIC_TIME()
    filters: dict[str, BroadcastFilter] = {}
    cancels: list[CALLBACK_TYPE] = []

    @callback
    def on_packet(info: BluetoothServiceInfoBleak) -> None:
        if pulled.done() or info.time < started:
            return
        advertisement = filters[info.address].fresh(
            info.source,
            info.time,
            info.service_data.get(SERVICE_DATA_UUID),
            info.raw,
            # Without raw data, old packets are repeated in new ones. Only a change
            # proves that the cord was pulled just now.
            active=False,
        )
        if advertisement is not None and advertisement.cord_pulled:
            pulled.set_result(info)

    @callback
    def watch(found: str) -> None:
        """Listen to every packet of a blind, as on_blind only gets changes."""
        filters[found] = BroadcastFilter(found)
        cancels.append(
            bluetooth.async_register_advertisement_callback(hass, on_packet, found)
        )

    @callback
    def on_blind(info: BluetoothServiceInfoBleak, _: BluetoothChange) -> None:
        if info.address not in filters and info.address not in skipped:
            watch(info.address)
            # This may be the only packet that tells about the pull.
            on_packet(info)

    # This also passes on the blinds that were heard before.
    cancels.extend(
        [
            bluetooth.async_register_callback(
                hass, on_blind, matcher, BluetoothScanningMode.ACTIVE
            )
            for matcher in (
                BluetoothCallbackMatcher(service_uuid=SERVICE_UUID, connectable=False),
                BluetoothCallbackMatcher(local_name=LOCAL_NAME, connectable=False),
            )
        ]
    )
    scanning = hass.async_create_background_task(
        _async_scan(hass), f"{DOMAIN} scan for a pulled cord"
    )
    try:
        async with asyncio.timeout(PULL_TIMEOUT):
            return await pulled
    except TimeoutError:
        return None
    finally:
        scanning.cancel()
        for cancel in cancels:
            cancel()


async def _async_scan(hass: HomeAssistant) -> None:
    """Keep automatic scanners active, which they normally are only at times."""
    while True:
        started = hass.loop.time()
        try:
            await bluetooth.async_request_active_scan(hass, SCAN_SECONDS)
        except Exception:
            # Scanners that are always active do not need this.
            _LOGGER.exception("Could not request an active scan")
        if hass.loop.time() - started < 1:
            await asyncio.sleep(1)


async def async_pair(hass: HomeAssistant, name: str, address: str) -> PairedBlind:
    """Pair a blind, and give its new key to the entry if there is one.

    Dialogs that do this at the same time share the result. Raises BlindError.
    """
    pairings = hass.data.setdefault(DATA_PAIRINGS, {})
    task: asyncio.Task[PairedBlind] | None = pairings.get(address)
    if task is None:
        task = hass.async_create_task(
            _async_pair(hass, name, address), f"{DOMAIN} pairing", eager_start=False
        )
        pairings[address] = task

        @callback
        def done(task: asyncio.Task[PairedBlind]) -> None:
            pairings.pop(address, None)
            if not task.cancelled():
                # Nobody may be left to notice an error.
                task.exception()

        task.add_done_callback(done)
    # Unlike awaiting the task, this does not cancel it with the dialog.
    await asyncio.wait({task})
    return task.result()


async def _async_pair(hass: HomeAssistant, name: str, address: str) -> PairedBlind:
    coordinator = loaded_coordinator(configured_blind(hass, address))

    async def save(key: bytes) -> None:
        await async_save_new_key(hass, address, key.hex())

    client = create_client(hass, name, address, None)
    # A blind accepts one connection, which a command may be using.
    async with coordinator.client.paused() if coordinator else nullcontext():
        # These may have changed while this waited for the connection.
        known = [bytes.fromhex(k) for k in await async_remembered_keys(hass, address)]
        if entry := configured_blind(hass, address):
            known = [*_parse_key(entry), *known]
        try:
            new_key, state = await client.pair(list(dict.fromkeys(known)), save)
        finally:
            await client.close()
        paired = PairedBlind(new_key.hex(), state)
        _use(hass, address, paired)
    return paired


def _parse_key(entry: BlindConfigEntry) -> list[bytes]:
    """Return the key of an entry, unless it is damaged."""
    key = entry.data[CONF_KEY]
    return [bytes.fromhex(key)] if is_key(key) else []


@callback
def _use(hass: HomeAssistant, address: str, paired: PairedBlind) -> None:
    """Go on with the new key, whether or not the dialog is still open."""
    entry = configured_blind(hass, address)
    if entry is None:
        return
    # The entry may have been reloaded meanwhile.
    if coordinator := loaded_coordinator(entry):
        coordinator.async_use_key(paired.key, paired.state)
        return
    hass.data.setdefault(DATA_FIRST_STATES, {})[address] = paired.state
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_KEY: paired.key}
    )

    @callback
    def load(_: datetime) -> None:
        async_load_again(hass, address)

    # The dialog does this as well, but it may be closed.
    async_call_later(hass, RELOAD_DELAY, HassJob(load, cancel_on_shutdown=True))


@callback
def async_load_again(hass: HomeAssistant, address: str) -> None:
    """Load a blind that could not be used without its new key.

    Home Assistant closes dialogs that ask for a new key when it does that.
    """
    entry = configured_blind(hass, address)
    if entry is None:
        return
    coordinator = loaded_coordinator(entry)
    if coordinator is None or coordinator.client.key != bytes.fromhex(
        entry.data[CONF_KEY]
    ):
        # It may also have been loaded with the old key meanwhile.
        hass.config_entries.async_schedule_reload(entry.entry_id)


@callback
def async_offer_again(hass: HomeAssistant, address: str) -> None:
    """Offer a blind that was paired, but not added, once pairing has ended."""

    async def offer_again() -> None:
        if configured_blind(hass, address) is not None or hass.is_stopping:
            return
        if (
            ignored := hass.config_entries.async_entry_for_domain_unique_id(
                DOMAIN, address
            )
        ) and await async_remembered_keys(hass, address):
            # Whoever paired it does not want to ignore it any more.
            await hass.config_entries.async_remove(ignored.entry_id)
        bluetooth.async_rediscover_address(hass, address)

    @callback
    def offer(_: object = None) -> None:
        hass.async_create_task(offer_again(), f"{DOMAIN} offer a blind")

    if pairing := hass.data.get(DATA_PAIRINGS, {}).get(address):
        pairing.add_done_callback(offer)
    else:
        offer()
