"""Tests for reading the backup of the app."""

from base64 import b64encode
import json
from pathlib import Path
from typing import Any

import pytest

from custom_components.mysmartblinds.importer import (
    InvalidBackupError,
    NoBlindsError,
    parse_address,
    parse_backup,
    parse_key,
    read_backup,
)

from .helpers import ADDRESS, KEY, OTHER_ADDRESS, encode_address, make_backup

THIRD_ADDRESS = "11:22:33:44:55:88"
ENCODED_KEY = b64encode(bytes.fromhex(KEY)).decode()
LONG_KEY = b64encode(b"\x07" + bytes.fromhex(KEY)).decode()


def _backup(*blinds: Any) -> bytes:
    """Return a backup with exactly these blinds in one room."""
    backup = make_backup({"Kitchen": {}})
    backup["user"]["rooms"][0]["blinds"] = list(blinds)
    return json.dumps(backup).encode()


def _blind(**changes: Any) -> dict[str, Any]:
    return {
        "encodedMacAddress": encode_address(ADDRESS),
        "encodedPasskey": ENCODED_KEY,
        "name": "Left",
    } | changes


def test_backup(tmp_path: Path) -> None:
    """All blinds are found, and nothing else is kept."""
    backup = make_backup(
        {
            "Kitchen": {"Left": (ADDRESS, KEY)},
            "Attic": {},
            "Office": {"Left": (OTHER_ADDRESS, "060504030201")},
        },
        {"Spare": (THIRD_ADDRESS, KEY)},
    )
    path = tmp_path / "backup.json"
    path.write_text(json.dumps(backup, indent=2), "utf-8")
    found = read_backup(path)
    assert [(b.address, b.name, b.key, b.room) for b in found] == [
        (ADDRESS, "Left", KEY, "Kitchen"),
        (OTHER_ADDRESS, "Left", "060504030201", "Office"),
        (THIRD_ADDRESS, "Spare", KEY, ""),
    ]
    assert "Secret" not in repr(found)
    assert KEY not in repr(found)


def test_blind_that_is_listed_twice() -> None:
    """It is added once."""
    found = parse_backup(_backup(_blind(), _blind(name="Again")))
    assert [blind.name for blind in found] == ["Left"]


def test_newer_backup() -> None:
    """Additions to the format do no harm."""
    backup = json.loads(_backup(_blind(color="white"))) | {"schemaVersion": 2, "x": []}
    assert len(parse_backup(json.dumps(backup).encode())) == 1


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
@pytest.mark.parametrize("ascii_only", [True, False])
def test_encodings(encoding: str, ascii_only: bool) -> None:
    """Other programs may have saved the file again."""
    backup = json.loads(_backup(_blind(name="Küche 😀")))
    data = json.dumps(backup, ensure_ascii=ascii_only).encode(encoding)
    assert parse_backup(data)[0].name == "Küche 😀"


@pytest.mark.parametrize("quoted", [rb"A\ud83d", rb"A\ud83d\ude00", rb"\u0000"])
def test_names_can_always_be_sent_to_the_browser(quoted: bytes) -> None:
    """Half a character would make the whole form fail."""
    data = _backup(_blind(name="NAME")).replace(b"NAME", quoted)
    (blind,) = parse_backup(data.replace(b"Kitchen", quoted))
    assert blind.name.encode()
    assert blind.room.encode()


@pytest.mark.parametrize("name", ["", "  ", None, 5, ["x"]])
def test_missing_name(name: Any) -> None:
    """Such a blind can be renamed later."""
    assert parse_backup(_backup(_blind(name=name)))[0].name == "Blind 55:66"


def test_key_with_an_extra_byte() -> None:
    """Only the last 6 bytes count."""
    assert parse_backup(_backup(_blind(encodedPasskey=LONG_KEY)))[0].key == KEY


@pytest.mark.parametrize(
    "damaged",
    [
        None,
        "text",
        {},
        _blind(encodedMacAddress=None),
        _blind(encodedMacAddress="AAAA"),
        _blind(encodedMacAddress="é"),
        _blind(encodedPasskey=None),
        _blind(encodedPasskey=""),
        _blind(encodedPasskey="AAAA"),
        # Blinds report this instead of their key.
        _blind(encodedPasskey="////////"),
        _blind(encodedPasskey=[1]),
    ],
)
def test_unusable_blinds_are_skipped(damaged: Any) -> None:
    """One bad entry does not affect the others."""
    good = _blind(encodedMacAddress=encode_address(OTHER_ADDRESS), name="Good")
    assert [b.name for b in parse_backup(_backup(damaged, good))] == ["Good"]
    with pytest.raises(NoBlindsError):
        parse_backup(_backup(damaged))


@pytest.mark.parametrize("user", [None, [], {}, {"rooms": 1}, {"rooms": [1, {}]}])
def test_backup_without_blinds(user: Any) -> None:
    """The user has to know that it is the right file, but empty."""
    data = json.dumps({"format": "mysmartblinds-offline-backup", "user": user})
    with pytest.raises(NoBlindsError):
        parse_backup(data.encode())


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"secret",
        b"\x00\xff\xfe",
        b"[" * 100_000,
        b"1" * 5000,
        b"[]",
        b"null",
        b'{"format": "secret"}',
        b'{"format": ["mysmartblinds-offline-backup"]}',
        b'{"user": {"rooms": []}}',
    ],
)
def test_other_files(data: bytes) -> None:
    """No file causes another error, or is quoted in one."""
    with pytest.raises(InvalidBackupError) as raised:
        parse_backup(data)
    assert "secret" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_large_file(tmp_path: Path) -> None:
    """It is not even read."""
    path = tmp_path / "video.json"
    path.write_bytes(_backup(_blind()) + b" " * 1_000_000)
    with pytest.raises(InvalidBackupError):
        read_backup(path)


@pytest.mark.parametrize(
    "text", [ADDRESS, ADDRESS.lower(), "112233445566", " 11-22-33-44-55-66 "]
)
def test_address(text: str) -> None:
    """Addresses can be written in any common way."""
    assert parse_address(text) == ADDRESS


@pytest.mark.parametrize("text", ["", "11:22:33:44:55", "zz:22:33:44:55:66"])
def test_invalid_address(text: str) -> None:
    """Everything else is refused."""
    with pytest.raises(ValueError, match=r".*"):
        parse_address(text)


@pytest.mark.parametrize(
    "text",
    [KEY, KEY.upper(), "01 02 03 04 05 AB", ENCODED_KEY, LONG_KEY, f" {ENCODED_KEY} "],
)
def test_key(text: str) -> None:
    """Keys can be hexadecimal or in the app's encoding."""
    assert parse_key(text) == KEY


@pytest.mark.parametrize("text", ["", "12", "////////", "AAAA", "?", "é"])
def test_invalid_key(text: str) -> None:
    """Among them is the value that blinds report instead of their key."""
    with pytest.raises(ValueError, match=r".*"):
        parse_key(text)
