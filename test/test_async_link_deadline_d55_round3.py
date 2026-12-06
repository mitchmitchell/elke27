from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest

from elke27_lib import Elke27Client, Elke27LinkTimeoutError
from elke27_lib import linking_thread as linking
from elke27_lib.errors import E27LinkTimeout, E27TransportError
from elke27_lib.kernel_loop import E27Kernel
from elke27_lib.link_deadline import LinkDeadline
from elke27_lib.linking_thread import E27Identity, E27LinkKeys
from test.helpers.panel_simulator import (
    IDENTITY as SIM_IDENTITY,
)
from test.helpers.panel_simulator import (
    LINK_API_ACCESS_CODE,
    LINK_API_PASSPHRASE,
    PanelSimulator,
)


@dataclass
class _Clock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_async_link_silent_api_link_reports_api_link_phase() -> None:
    """G9: a silent API_LINK over a real socket is phase api_link through the public API."""
    with PanelSimulator(link_api_mode="silent") as sim:
        with pytest.raises(Elke27LinkTimeoutError) as exc:
            await Elke27Client().async_link(
                sim.host,
                sim.port,
                access_code=LINK_API_ACCESS_CODE,
                passphrase=LINK_API_PASSPHRASE,
                client_identity={
                    "mn": SIM_IDENTITY.mn,
                    "sn": SIM_IDENTITY.sn,
                    "fwver": "1",
                    "hwver": "1",
                    "osver": "1",
                },
                total_timeout_s=1.0,
            )
    assert exc.value.phase == "api_link"
    assert exc.value.total_timeout_s == pytest.approx(1.0)
    assert "no API_LINK reply" in str(exc.value)


@pytest.mark.asyncio
async def test_kernel_link_timeout_sets_cancel_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """§3: when the kernel's own timeout fires, the worker's cancel event is set."""
    seen: list[threading.Event] = []
    released = threading.Event()

    def _worker(_host: object, _port: object, **kwargs: object) -> E27LinkKeys:
        cancel = kwargs["cancel_event"]
        assert isinstance(cancel, threading.Event)
        seen.append(cancel)
        cancel.wait(5.0)
        released.set()
        raise E27LinkTimeout(phase="connect", total_timeout_s=0.3)

    monkeypatch.setattr(linking, "do_tcp_api_link", _worker)

    class _Creds:
        access_code = "1"
        passphrase = "2"

    with pytest.raises(E27LinkTimeout):
        await E27Kernel().link(
            {"host": "127.0.0.1", "port": 1},
            E27Identity(mn="m", sn="s", fwver="1", hwver="1", osver="1"),
            _Creds(),
            deadline=LinkDeadline.from_duration(0.3),
        )
    assert seen[0].is_set()
    assert released.wait(2.0)


def test_send_error_after_expiry_that_is_not_a_timeout_stays_transport_error() -> None:
    """G4: only a TimeoutError cause after expiry maps to the link timeout."""
    clock = _Clock()

    class _ResetSock:
        def gettimeout(self) -> float | None:
            return None

        def settimeout(self, _value: float | None) -> None:
            return None

        def recv(self, _n: int) -> bytes:
            raise TimeoutError

        def sendall(self, _data: bytes) -> None:
            clock.now += 5.0
            raise ConnectionResetError("reset by peer")

    with pytest.raises(E27TransportError) as exc:
        linking.perform_api_link(
            sock=_ResetSock(),
            client_identity=E27Identity(mn="m", sn="s", fwver="1", hwver="1", osver="1"),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=LinkDeadline.from_duration(1.0, monotonic=clock.monotonic),
        )
    assert not isinstance(exc.value, E27LinkTimeout)
