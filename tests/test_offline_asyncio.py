"""The event-loop wakeup pipe must work with offline connection guards."""

import asyncio
import socket as net
from socket import socket

import pytest

from tests.socketpair_support import _SYSTEM_FALLBACK, allow_socketpair_connect


def _tcp_socketpair() -> tuple[socket, socket]:
    """Model the fallback on older POSIX Pythons that only ship a native pair."""
    with socket(net.AF_INET, net.SOCK_STREAM, 0) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        writer = socket(net.AF_INET, net.SOCK_STREAM, 0)
        try:
            writer.connect(listener.getsockname())
            reader, _ = listener.accept()
        except BaseException:
            writer.close()
            raise
    return reader, writer


def test_offline_guard_allows_asyncio_wakeup_without_unblocking_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = getattr(net, "_fallback_socketpair", _SYSTEM_FALLBACK or _tcp_socketpair)
    monkeypatch.setattr(net, "_fallback_socketpair", fallback, raising=False)
    monkeypatch.setattr(net, "socketpair", fallback)

    def deny(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected network access")

    monkeypatch.setattr(socket, "connect", deny)
    monkeypatch.setattr(net, "getaddrinfo", deny)
    with pytest.raises(pytest.fail.Exception, match="Unexpected network access"):
        net.socketpair()

    with allow_socketpair_connect():
        loop_factory = getattr(asyncio, "ProactorEventLoop", asyncio.SelectorEventLoop)
        with asyncio.Runner(loop_factory=loop_factory) as runner:
            assert runner.run(asyncio.to_thread(int, "7")) == 7

        with socket() as application_socket, pytest.raises(pytest.fail.Exception, match="Unexpected network access"):
            application_socket.connect(("127.0.0.1", 1))
        with pytest.raises(pytest.fail.Exception, match="Unexpected network access"):
            net.create_connection(("example.invalid", 443))

        reader, writer = net.socketpair()
        with reader, writer, pytest.raises(pytest.fail.Exception, match="Unexpected network access"):
            writer.connect(("127.0.0.1", 1))

    assert net.socketpair is fallback
