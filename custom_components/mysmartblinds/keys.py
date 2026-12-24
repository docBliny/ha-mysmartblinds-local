"""Keys that must not get lost.

A paired blind never reveals its key again, so losing one means a physical reset
and a new calibration. Keys are therefore kept when an entry is removed, and a new
one is saved here before the blind learns that it is in use.
"""

import asyncio
from datetime import datetime
import json
import logging
from pathlib import Path
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store

from .blind.const import KEY_LENGTH
from .blind.exceptions import BlindKeyNotSavedError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# A blind has only one key, but it is not always certain which one.
MAX_KEYS = 5
RETRY_DELAY = 60


class _KeyStore:
    """The keys of all blinds that were paired or removed, newest first."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        # Atomic writes are on the disk before this goes on, even if the power fails.
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            f"{DOMAIN}.removed_keys",
            private=True,
            atomic_writes=True,
        )
        # This is right even if the file could not be written.
        self._keys: dict[str, list[str]] | None = None
        # Blinds that are removed together must not overwrite each other's keys.
        self._lock = asyncio.Lock()
        self._retry: CALLBACK_TYPE | None = None

    async def _async_load(self) -> dict[str, list[str]]:
        if self._keys is None:
            loaded = await self._store.async_load() or {}
            self._keys = self._keys or {
                address: _valid_keys(keys) for address, keys in loaded.items()
            }
        return self._keys

    async def async_get(self, address: str) -> list[str]:
        return list((await self._async_load()).get(address, []))

    async def async_add(self, address: str, key: str, *, is_newest: bool) -> bool:
        """Add a key, and return whether it is in the file."""
        async with self._lock:
            all_keys = await self._async_load()
            keys = all_keys.get(address, [])
            if is_newest:
                keys = [key, *(other for other in keys if other != key)]
            elif key not in keys:
                keys = [*keys[:1], key, *keys[1:]]
            all_keys[address] = keys[:MAX_KEYS]
            return await self._async_save()

    async def _async_save(self) -> bool:
        """Save everything, and look whether that worked.

        Home Assistant only logs an error if it cannot write a file, and it does not
        write any while it stops.
        """
        assert self._keys is not None
        await self._store.async_save(self._keys)
        saved = await self._hass.async_add_executor_job(_read_keys, self._store.path)
        if saved == self._keys:
            return True
        if self._retry is None and not self._hass.is_stopping:
            self._retry = async_call_later(
                self._hass,
                RETRY_DELAY,
                HassJob(self._async_try_again, cancel_on_shutdown=True),
            )
        return False

    async def _async_try_again(self, _: datetime) -> None:
        self._retry = None
        async with self._lock:
            await self._async_save()


@singleton(f"{DOMAIN}_removed_keys")
def _store(hass: HomeAssistant) -> _KeyStore:
    return _KeyStore(hass)


def _valid_keys(keys: object) -> list[str]:
    """Return the keys that can be used."""
    if not isinstance(keys, list):
        return []
    return [key for key in keys if isinstance(key, str) and is_key(key)]


def is_key(key: object) -> bool:
    """Return whether this is a key in the form that this integration uses."""
    try:
        return isinstance(key, str) and len(bytes.fromhex(key)) == KEY_LENGTH
    except ValueError:
        return False


async def async_remember_key(hass: HomeAssistant, address: str, key: object) -> None:
    """Keep the key of a blind that is removed.

    If pairing has saved another key, that one is newer.
    """
    if not isinstance(key, str) or not is_key(key):
        _LOGGER.debug("Ignoring a damaged key")
        return
    if not await _store(hass).async_add(address, key, is_newest=False):
        _LOGGER.error(
            "The key of a removed blind could not be saved. Home Assistant tries this "
            "again every minute. Do not restart it before its disk has space again"
        )


async def async_remembered_keys(hass: HomeAssistant, address: str) -> list[str]:
    """Return the keys of a blind that was removed or paired earlier, newest first."""
    return await _store(hass).async_get(address)


async def async_save_new_key(hass: HomeAssistant, address: str, key: str) -> None:
    """Save the key of a blind that is about to be paired, or raise an error."""
    is_saved = await _store(hass).async_add(address, key, is_newest=True)
    if not is_saved or hass.is_stopping:
        raise BlindKeyNotSavedError("Home Assistant could not save the key")


def _read_keys(path: str) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))["data"]
    except (OSError, ValueError, KeyError, TypeError) as err:
        _LOGGER.error("Could not read the saved keys: %s", type(err).__name__)
        return None
