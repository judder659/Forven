"""Keep offline connect guards out of CPython's socketpair implementation."""

import _socket
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from types import FunctionType
from typing import Any
from unittest.mock import patch


# Older CPython versions only expose the fallback under its public name.
_SYSTEM_FALLBACK = None if hasattr(_socket, "socketpair") else socket.socketpair


@contextmanager
def allow_socketpair_connect() -> Iterator[None]:
    """Give the TCP fallback's private client its native connect during setup."""
    fallback = getattr(socket, "_fallback_socketpair", _SYSTEM_FALLBACK)
    if fallback is not socket.socketpair:
        yield
        return

    class PairSocket(socket.socket):
        pass

    def open_pair_socket(family: int, kind: int, proto: int) -> PairSocket:
        sock = PairSocket(family, kind, proto)
        sock.connect = socket.SocketType.connect.__get__(sock)
        return sock

    # Windows asyncio creates its wakeup pipe with this stdlib function. Run
    # the same code with a local constructor and leave global guards in place,
    # including for any other threads running during the call.
    isolated_fallback = FunctionType(
        fallback.__code__,
        dict(fallback.__globals__, socket=open_pair_socket),
        argdefs=fallback.__defaults__,
    )

    def socketpair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        reader, writer = isolated_fallback(*args, **kwargs)
        del writer.connect
        return reader, writer

    with patch.object(socket, "socketpair", socketpair):
        yield
