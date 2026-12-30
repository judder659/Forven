"""A streaming, authenticated format for a single immutable Forven file.

The public prefix contains only a version, KDF salt and unique file salt.
A fresh per-file key lets each record use its sequence number as its nonce.
Authenticate each block before inflation. A final encrypted digest commits to
the complete plaintext, including the empty file. Never extract a partial file
to a visible recovery path or use an archive filename as a directory.
"""
from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from forven.result_artifacts import open_result_file, safe_directory, safe_result_artifact_key

_MAGIC = b"FORVEN\x01"
_CHUNK = 512 * 1024
_LENGTH = struct.Struct(">I")
_SIZE = struct.Struct(">Q")


class ArchiveError(Exception):
    """An operator-facing message, safe to show without error details."""


@dataclass(frozen=True)
class Receipt:
    name: str
    size: int
    sha256: str


def derive_key(phrase: str, salt: bytes) -> bytes:
    if len(salt) != 16 or not 14 <= len(phrase.strip()) <= 1024:
        raise ArchiveError("Use a recovery passphrase of 14 to 1,024 characters.")
    return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(phrase.encode("utf-8"))


def _cipher(key: bytes, prefix: bytes) -> AESGCM:
    subkey = HKDF(algorithm=hashes.SHA256(), length=32, salt=prefix[-16:], info=_MAGIC).derive(key)
    return AESGCM(subkey)


def _validate_name(name: str) -> None:
    if (
        not 1 <= len(name) <= 255 or name.startswith(".") or safe_result_artifact_key(name) != name
        or not name.endswith((".json", ".db")) or name.split(".")[0].upper() in
        {"AUX", "NUL", "CON", "PRN", *(f"{stem}{i}" for stem in ("COM", "LPT") for i in range(10))}
    ):
        raise ArchiveError("The archive contains an invalid file name. Keep the original and check your backup.")


def seal(source: Path, destination: Path, key: bytes, salt: bytes) -> Receipt:
    """Write an exclusive staging file. The caller verifies and publishes it."""
    _validate_name(source.name)
    with open(source, "rb", opener=open_result_file) as src, destination.open("xb") as out:
        return seal_blocks(source.name, os.fstat(src.fileno()).st_size,
                           iter(lambda: src.read(_CHUNK), b""), out, key, salt)


def seal_blocks(
    name: str, size: int, blocks: Iterable[bytes], out: BinaryIO, key: bytes, salt: bytes,
) -> Receipt:
    """Seal a fixed-size, bounded stream using the same recoverable archive format."""
    _validate_name(name)
    if len(key) != 32 or len(salt) != 16:
        raise ArchiveError("The archive key is invalid. Reconnect the folder using your recovery passphrase.")
    prefix = _MAGIC + salt + os.urandom(16)
    cipher = _cipher(key, prefix)
    digest = hashlib.sha256()
    count = 0
    out.write(prefix)

    def write(index: int, data: bytes) -> None:
        record = cipher.encrypt(index.to_bytes(12, "big"), data, prefix)
        out.write(_LENGTH.pack(len(record)))
        out.write(record)

    write(0, _SIZE.pack(size) + name.encode("ascii"))
    seq = 1
    for block in blocks:
        if not block or len(block) != min(_CHUNK, size - count):
            raise ArchiveError("The local file changed during the copy. Review it and try again.")
        count += len(block)
        digest.update(block)
        write(seq, zlib.compress(block, level=1))
        seq += 1
    if count != size:
        raise ArchiveError("The local file changed during the copy. Review it and try again.")
    write(seq, digest.digest())
    out.flush()
    os.fsync(out.fileno())
    return Receipt(name, count, digest.hexdigest())


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ArchiveError("The archive is incomplete. Reconnect the drive and verify the original.")
    return data


def verify(
    path: Path, *, key: bytes | None = None, phrase: str | None = None, output: BinaryIO | None = None,
) -> Receipt:
    """Fully decrypt and hash the copy, optionally to a private temporary file."""
    try:
        with open(path, "rb", opener=open_result_file) as src:
            prefix = _read_exact(src, len(_MAGIC) + 32)
            if not prefix.startswith(_MAGIC):
                raise ArchiveError("This is not a supported Forven archive. Check the file and version.")
            if key is None:
                key = derive_key(phrase or "", prefix[len(_MAGIC):-16])
            cipher = _cipher(key, prefix)

            def read(index: int) -> bytes:
                length, = _LENGTH.unpack(_read_exact(src, _LENGTH.size))
                if not 16 <= length <= _CHUNK + 2048:
                    raise ArchiveError("A record has an invalid length. Check the archive and try another copy.")
                return cipher.decrypt(index.to_bytes(12, "big"), _read_exact(src, length), prefix)

            meta = read(0)
            size, = _SIZE.unpack(meta[:_SIZE.size])
            name = meta[_SIZE.size:].decode("ascii")
            _validate_name(name)
            count = 0
            digest = hashlib.sha256()
            seq = 1
            while count < size:
                inflater = zlib.decompressobj()
                block = inflater.decompress(read(seq), _CHUNK + 1)
                if len(block) != min(size - count, _CHUNK) or not inflater.eof or inflater.unused_data:
                    raise ArchiveError("A compressed block is incomplete. Check the archive and try another copy.")
                digest.update(block)
                if output is not None:
                    output.write(block)
                count += len(block)
                seq += 1
            if read(seq) != digest.digest() or src.read(1):
                raise ArchiveError("The archive digest does not match. Preserve the local file and retry.")
            return Receipt(name, size, digest.hexdigest())
    except (InvalidTag, zlib.error, struct.error, UnicodeError, ValueError) as exc:
        raise ArchiveError("The archive did not verify. Check the passphrase, file and drive.") from exc


def restore(path: Path, destination: Path, phrase: str) -> Receipt:
    """Restore to a new, private directory. Never replace an existing file."""
    path = path.expanduser().absolute()
    destination = destination.expanduser().absolute()
    if not safe_directory(destination.parent) or os.path.lexists(destination):
        raise ArchiveError("Choose a new recovery directory inside an existing local folder.")
    destination.mkdir(mode=0o700)
    try:
        with tempfile.TemporaryDirectory(dir=destination) as temp:
            pending = Path(temp) / "recovering"
            with pending.open("xb") as output:
                receipt = verify(path, phrase=phrase, output=output)
                output.flush()
                os.fsync(output.fileno())
            with pending.open("rb") as restored:
                if hashlib.file_digest(restored, "sha256").hexdigest() != receipt.sha256:
                    raise ArchiveError("The restored file failed verification. Check local disk health.")
            target = destination / receipt.name
            if os.path.lexists(target):
                raise ArchiveError("A file appeared in the recovery folder. Choose another directory.")
            pending.rename(target)
            return receipt
    except BaseException:
        try:
            destination.rmdir()
        except OSError:
            pass
        raise
