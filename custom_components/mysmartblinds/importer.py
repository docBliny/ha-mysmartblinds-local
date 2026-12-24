"""Reads blinds and their keys from the backup file of the MySmartBlinds app."""

from base64 import b64decode
from collections.abc import Iterator
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from .blind.const import ADDRESS_LENGTH, KEY_LENGTH

BACKUP_FORMAT = "mysmartblinds-offline-backup"
# A blind needs about 300 bytes.
MAX_FILE_SIZE = 1_000_000

_SEPARATORS = re.compile(r"[\s:.-]")


class InvalidBackupError(ValueError):
    """The file is not a backup of the app."""


class NoBlindsError(ValueError):
    """The backup contains no blind that can be used."""


@dataclass(frozen=True, slots=True)
class FoundBlind:
    """A blind to add."""

    address: str
    name: str
    key: str = field(repr=False)
    room: str = ""


def parse_address(text: str) -> str:
    """Return an address as Home Assistant writes it."""
    return _parse_hex(text, ADDRESS_LENGTH).hex(":").upper()


def parse_key(text: str) -> str:
    """Return a key in hexadecimal, from hexadecimal or the app's encoding."""
    try:
        return _parse_hex(text, KEY_LENGTH).hex()
    except ValueError:
        return _decode_key(text)


def _parse_hex(text: str, length: int) -> bytes:
    data = bytes.fromhex(_SEPARATORS.sub("", text))
    if len(data) != length:
        raise ValueError("Wrong length")
    return data


def _decode_key(text: str) -> str:
    data = b64decode(text.strip(), validate=True)
    # Some keys have an extra byte in front.
    if len(data) not in (KEY_LENGTH, KEY_LENGTH + 1):
        raise ValueError("Wrong length")
    key = data[-KEY_LENGTH:]
    if key == b"\xff" * KEY_LENGTH:
        raise ValueError("This is what a blind reports instead of its key")
    return key.hex()


def _decode_address(text: str) -> str:
    data = b64decode(text.strip(), validate=True)
    if len(data) != ADDRESS_LENGTH:
        raise ValueError("Wrong length")
    return data[::-1].hex(":").upper()


def read_backup(path: Path) -> list[FoundBlind]:
    """Read all blinds from a backup file."""
    if path.stat().st_size > MAX_FILE_SIZE:
        raise InvalidBackupError("Too large")
    return parse_backup(path.read_bytes())


def parse_backup(data: bytes) -> list[FoundBlind]:
    """Find all blinds in the content of a backup file.

    Everything else in it, such as the location of the home, is dropped here.
    """
    try:
        document = json.loads(data)
    except ValueError, RecursionError:
        # The error may quote the file, so it is not passed on.
        raise InvalidBackupError("Not JSON") from None
    if not isinstance(document, dict) or document.get("format") != BACKUP_FORMAT:
        raise InvalidBackupError("Another format")
    # The version of the format does not matter as long as blinds are found.
    found: dict[str, FoundBlind] = {}
    for blind, room in _blinds(document.get("user")):
        if (usable := _read_blind(blind, room)) is not None:
            found.setdefault(usable.address, usable)
    if not found:
        raise NoBlindsError("No blinds")
    return list(found.values())


def _blinds(user: Any) -> Iterator[tuple[dict[str, Any], str]]:
    """Yield all blinds with the names of their rooms."""
    if not isinstance(user, dict):
        return
    for room in _mappings(user.get("rooms")):
        for blind in _mappings(room.get("blinds")):
            yield blind, _clean(room.get("name"))
    for blind in _mappings(user.get("unassignedBlinds")):
        yield blind, ""


def _mappings(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _clean(text: Any) -> str:
    """Return a name that can be sent to a browser, which half an emoji cannot."""
    if not isinstance(text, str):
        return ""
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace").strip()


def _read_blind(blind: dict[str, Any], room: str) -> FoundBlind | None:
    """Return a blind if it has a usable address and key."""
    address, key = blind.get("encodedMacAddress"), blind.get("encodedPasskey")
    if not isinstance(address, str) or not isinstance(key, str):
        return None
    try:
        address, key = _decode_address(address), _decode_key(key)
    except ValueError:
        return None
    name = _clean(blind.get("name")) or f"Blind {address[-5:]}"
    return FoundBlind(address, name, key, room)
