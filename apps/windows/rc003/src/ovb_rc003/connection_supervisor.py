"""Generic connect/run/cleanup/retry loop, decoupled from any concrete BLE,
HID, or audio backend so it is unit-testable with fake async callables (see
tests/test_connection_supervisor.py) rather than requiring real hardware or
a live WinRT/hidapi/PortAudio runtime.

Added after XRBM-014 review RETRY P1 #2: the previous app.py connected once
and waited forever, with no reconnect loop and no guarantee that cleanup ran
on every failure path. This module makes both properties structural:

- ``cleanup`` always runs after every ``connect``/``wait`` attempt, whether
  that attempt succeeded, raised, or was ended by ``request_reconnect()`` -
  it is the only ``finally`` in the loop body.
- A failed or ended attempt can reconnect after its resources are released.
- A connection deadline or reconnect request cancels pending connection I/O.

Thread safety (fixed after XRBM-014 review round 2 P1 #5): ``asyncio.Event``
is documented as not thread-safe - only code running on the event loop's own
thread may call ``.set()`` directly. ``request_reconnect()`` is invoked from
WinRT/worker-thread callbacks (a BLE disconnect notification, an ATVV
protocol error decoded on ble_transport_winrt.py's worker thread, a failed
audio-playback write), so it now always hops onto the owning loop via
``loop.call_soon_threadsafe()`` instead of mutating the event directly.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Optional

ConnectFn = Callable[[], Awaitable[None]]
CleanupFn = Callable[[], Awaitable[None]]
SleepFn = Callable[[float], Awaitable[None]]
DEFAULT_CONNECT_TIMEOUT_SECONDS = 45.0
CLEANUP_RETRY_DELAY_SECONDS = 0.25


class ConnectionSupervisor:
    def __init__(
        self,
        connect: ConnectFn,
        cleanup: CleanupFn,
        retry_delay: float = 2.0,
        max_retry_delay: Optional[float] = None,
        logger: Optional[logging.Logger] = None,
        sleep: SleepFn = asyncio.sleep,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        *,
        prepare: Optional[ConnectFn] = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        retry_cleanup_on: tuple[type[Exception], ...] = (),
    ) -> None:
        self._connect = connect
        self._prepare = prepare
        self._connect_timeout = connect_timeout
        self._connect_deadline: Optional[asyncio.Timeout] = None
        self._cleanup = cleanup
        self._retry_cleanup_on = retry_cleanup_on
        self._retry_delay = max(0.0, retry_delay)
        if max_retry_delay is None:
            max_retry_delay = self._retry_delay
        self._max_retry_delay = max(self._retry_delay, max_retry_delay)
        self._next_retry_delay = self._retry_delay
        self._logger = logger
        self._sleep = sleep
        # Captured at construction time (must happen on the loop that will
        # run run_forever()/stop()) so request_reconnect() can safely hop
        # back onto it from any other thread - see module docstring.
        self._loop = loop or asyncio.get_event_loop()
        self._disconnect_event = asyncio.Event()
        self._retry_now_event = asyncio.Event()
        self._stopping = False

        # Exposed for tests to assert on, without needing to intercept the
        # injected connect/cleanup callables themselves.
        self.attempt_count = 0
        self.cleanup_count = 0
        self.last_error: Optional[BaseException] = None

    @property
    def stopping(self) -> bool:
        return self._stopping

    def request_reconnect(self) -> None:
        """Call from any callback (a BLE disconnect notification, a protocol
        error, a dead HID listener, a failed playback write) to end the
        current attempt early and start a fresh connect/cleanup cycle.

        Safe to call from ANY thread, not only the event loop's own thread
        (XRBM-014 review round 2 P1 #5): hops onto the owning loop via
        ``call_soon_threadsafe`` rather than setting the ``asyncio.Event``
        directly, which is only safe from the loop thread itself.
        """

        if self._stopping or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self._interrupt_connection)
        except RuntimeError:
            # The event loop can close between is_closed() and the scheduling
            # call during process teardown. There is no live attempt left to
            # reconnect in that state, so this notification is safely stale.
            return

    def request_retry_now(self) -> None:
        """Interrupt a pending connect or wake the current retry backoff."""

        if self._stopping or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self._retry_now)
        except RuntimeError:
            return

    def _interrupt_connection(self) -> None:
        self._disconnect_event.set()
        deadline = self._connect_deadline
        if deadline is not None and not deadline.expired():
            deadline.reschedule(self._loop.time())

    def _retry_now(self) -> None:
        self._retry_now_event.set()
        if self._connect_deadline is not None:
            self._interrupt_connection()

    async def _wait_before_retry(self, delay: float) -> None:
        """Wait for the backoff or a user-requested immediate retry."""

        if delay <= 0.0:
            self._retry_now_event.clear()
            return
        sleep_task = asyncio.ensure_future(self._sleep(delay))
        retry_task = asyncio.ensure_future(self._retry_now_event.wait())
        tasks = (sleep_task, retry_task)
        try:
            done, _pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if retry_task in done:
                self._retry_now_event.clear()
            if sleep_task in done:
                await sleep_task
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _bounded_connect(self) -> bool:
        if self._prepare is not None:
            await self._prepare()
        if self._disconnect_event.is_set():
            return False
        try:
            async with asyncio.timeout(self._connect_timeout) as deadline:
                self._connect_deadline = deadline
                await self._connect()
            if deadline.expired():
                raise TimeoutError("connection callback returned after cancellation")
            return True
        except TimeoutError:
            if self._disconnect_event.is_set():
                return False
            raise
        finally:
            self._connect_deadline = None

    async def _finish_attempt(self) -> None:
        try:
            await self._cleanup()
        except self._retry_cleanup_on as exc:
            task = asyncio.current_task()
            if self._stopping or (task is not None and task.cancelling()):
                raise
            if self._logger is not None:
                self._logger.info("retrying connection cleanup: error_type=%s", type(exc).__name__)
            await asyncio.sleep(CLEANUP_RETRY_DELAY_SECONDS)
            await self._cleanup()
        self.cleanup_count += 1

    async def run_forever(self) -> None:
        while not self._stopping:
            self.attempt_count += 1
            self._disconnect_event.clear()
            connected = False
            try:
                self.last_error = None
                connected = await self._bounded_connect()
                if connected:
                    self._retry_now_event.clear()
                    await self._disconnect_event.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - deliberately broad: any
                # connect()/wait() failure must still fall through to cleanup
                # and a retry, never propagate out of the supervisor.
                self.last_error = exc
                if self._logger is not None:
                    self._logger.info(
                        "connection attempt failed: error_type=%s",
                        type(exc).__name__,
                    )
            finally:
                await self._finish_attempt()

            if self._stopping:
                break
            if connected:
                delay = self._retry_delay
                self._next_retry_delay = self._retry_delay
            else:
                delay = self._next_retry_delay
                self._next_retry_delay = min(
                    self._max_retry_delay,
                    max(self._retry_delay, self._next_retry_delay * 2),
                )
            await self._wait_before_retry(delay)

    async def stop(self) -> None:
        """Ends the loop after its current cleanup finishes. Safe to call
        even if run_forever() was never started or already finished.
        """

        self._stopping = True
        self._interrupt_connection()
        self._retry_now_event.set()
