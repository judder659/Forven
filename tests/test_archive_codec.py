"""A lost or malicious archive must not expose data or replace a live file."""
import hashlib
import os
import struct
from pathlib import Path

import pytest
from click.testing import CliRunner

from forven.cli import cli
from forven.storage_archive import codec


@pytest.mark.parametrize("length", [0, 1, codec._CHUNK, codec._CHUNK * 2 + 731])
def test_round_trip_streams_every_byte_and_randomizes_each_file(tmp_path: Path, length: int) -> None:
    source = tmp_path / "B00011_trades.json"
    content = os.urandom(length)
    source.write_bytes(content)
    key, salt = os.urandom(32), os.urandom(16)
    first, second = tmp_path / "a", tmp_path / "b"
    expected = codec.Receipt(source.name, length, hashlib.sha256(content).hexdigest())
    for dest in (first, second):
        assert codec.seal(source, dest, key, salt) == expected
        assert codec.verify(dest, key=key) == expected
        assert source.name.encode() not in dest.read_bytes()
        if length > 1024:
            assert content[:1024] not in dest.read_bytes()
    assert first.read_bytes() != second.read_bytes()
    with pytest.raises(FileExistsError):
        codec.seal(source, second, key, salt)
    assert codec.verify(second, key=key) == expected


@pytest.mark.parametrize("damage", ["truncated", "overlong", "swapped", "invalid_size", "wrong_key", "splice"])
def test_record_authentication_rejects_damaged_or_substituted_bytes(tmp_path: Path, damage: str) -> None:
    source = tmp_path / "forven-scheduled-20260101T120000Z.db"
    source.write_bytes(b"a" * codec._CHUNK + b"b" * codec._CHUNK)
    key, salt = os.urandom(32), os.urandom(16)
    first, second = tmp_path / "a", tmp_path / "b"
    codec.seal(source, first, key, salt)
    codec.seal(source, second, key, salt)
    data = first.read_bytes()
    header = len(codec._MAGIC) + 32

    def end(start: int) -> int:
        return start + 4 + struct.unpack(">I", data[start:start + 4])[0]

    record = end(header)
    next_record = end(record)
    final = end(next_record)
    if damage == "truncated":
        first.write_bytes(data[:final])
    elif damage == "overlong":
        first.write_bytes(data + b"extra")
    elif damage == "swapped":
        first.write_bytes(data[:record] + data[next_record:final] + data[record:next_record] + data[final:])
    elif damage == "invalid_size":
        first.write_bytes(data[:record] + b"\xff" * 4 + data[record + 4:])
    elif damage == "splice":
        first.write_bytes(data[:record] + second.read_bytes()[record:])
    else:
        key = os.urandom(32)
    with pytest.raises(codec.ArchiveError):
        codec.verify(first, key=key)


def test_independent_cli_recovery_never_overwrites_or_leaks_phrase(tmp_path: Path) -> None:
    source = tmp_path / "B00022_equity.json"
    source.write_bytes(b"independent recovery test" * 100)
    phrase = os.urandom(20).hex()
    salt = os.urandom(16)
    archive = tmp_path / "test.fva"
    receipt = codec.seal(source, archive, codec.derive_key(phrase, salt), salt)
    destination = tmp_path / "restored"
    runner = CliRunner()
    args = ["storage", "restore", str(archive), "--to", str(destination)]
    bad = runner.invoke(cli, args, input=phrase[::-1] + "\n")
    assert bad.exit_code != 0 and phrase[::-1] not in bad.output and not destination.exists()
    result = runner.invoke(cli, args, input=phrase + "\n")
    assert result.exit_code == 0 and phrase not in result.output and receipt.sha256 in result.output
    recovered = destination / source.name
    assert recovered.read_bytes() == source.read_bytes()
    recovered.write_bytes(b"preserve")
    assert runner.invoke(cli, args, input=phrase + "\n").exit_code != 0
    assert recovered.read_bytes() == b"preserve"


@pytest.mark.parametrize("name", ["../sibling.db", "CON.db", "win\\path.json", "other.txt", ".hidden.db"])
def test_no_path_or_device_names_from_archive_metadata(name: str) -> None:
    with pytest.raises(codec.ArchiveError):
        codec._validate_name(name)
