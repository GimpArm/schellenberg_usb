"""Core protocol tests for SchellenbergUsbApi.

Covers the transmit lock (regular, non-movement commands must still fully
serialize through it), the direct unlocked write used for blind moves
(open/close/stop - see control_blind), the busy/retry cycle (including the
eager-task-start regression described below), the connection-loss/disconnect
cleanup of that same retry state, and the three multi-phase RF sequences
(teach_motor, pair_device_and_wait, send_raw_transmit) - these were
previously only exercised indirectly through tests/test_config_flow.py's
config-flow-level tests (real API + FakeTransport, but driven through the
flow rather than called directly), so failure branches specific to each
function's own retry/ACK/block handling had no direct coverage here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util

import custom_components.schellenberg_usb.api as api_module
from custom_components.schellenberg_usb.api import (
    SchellenbergUsbApi,
    StopOutcome,
    parse_motor_position_frame,
)
from custom_components.schellenberg_usb.const import (
    CMD_ALLOW_PAIRING,
    CMD_DOWN,
    CMD_GET_PARAM_P,
    CMD_PAIR,
    CMD_STOP,
    CMD_TRANSMIT,
    CMD_UP,
    DOMAIN,
    MOVE_COMMAND_RESEND_DELAY_SECONDS,
    PAIRING_DEVICE_ENUM_START,
    SIGNAL_DEVICE_EVENT,
    SIGNAL_DEVICE_EVENT_CAPTURE,
    SIGNAL_GROUP_DEVICE_EVENT,
    SIGNAL_MOTOR_POSITION,
    STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS,
    STOP_COMMAND_RESEND_DELAY_SECONDS,
)
from tests.conftest import FakeTransport, written

# ---------------------------------------------------------------------------
# connect(): opens the serial port, verifies the stick, enters listening
# mode, then fetches the hub's device ID. Previously exercised only via the
# connected_api fixture (which sets the already-connected state directly,
# bypassing connect() entirely) or indirectly through a real failed handshake
# against a nonexistent port (Developer Tools' "Reset stick", which only
# reaches the outer connection exception, never verify_device()'s or
# _enter_listening_mode()'s own failure handling). verify_device(),
# _enter_listening_mode(), and get_device_id() are mocked here - their own
# wire-level behavior is a separate concern - so these tests are purely
# about connect() correctly sequencing and reacting to them.
# ---------------------------------------------------------------------------


async def test_connect_success_initializes_state_and_fetches_hub_id(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")
    fake_transport = FakeTransport()
    monkeypatch.setattr(
        api_module.serialx,  # type: ignore[attr-defined]
        "create_serial_connection",
        AsyncMock(return_value=(fake_transport, Mock())),
    )
    monkeypatch.setattr(api, "verify_device", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "_enter_listening_mode", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "get_device_id", AsyncMock(return_value="A1B2C3"))

    result = await api.connect()

    assert result is True
    assert api._is_connected is True
    assert api._hub_id == "A1B2C3"
    assert api._transport is fake_transport  # type: ignore[comparison-overlap]


async def test_connect_resets_state_when_verification_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stick that answers but fails verify_device() - not a genuine
    Schellenberg stick - must not be left half-connected.
    """
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")
    fake_transport = FakeTransport()
    monkeypatch.setattr(
        api_module.serialx,  # type: ignore[attr-defined]
        "create_serial_connection",
        AsyncMock(return_value=(fake_transport, Mock())),
    )
    monkeypatch.setattr(api, "verify_device", AsyncMock(return_value=False))

    result = await api.connect()

    assert result is False
    assert api._is_connected is False
    assert api._transport is None
    assert fake_transport.is_closing() is True
    # A real failed handshake schedules a retry via async_call_later, which
    # would otherwise outlive this test as a "lingering timer" - clean it up
    # the same way test_developer_tools_reset_stick already does.
    await api.disconnect()


async def test_connect_resets_state_when_listening_mode_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same recovery as the verification-failure case above, for the other
    way a freshly opened port can fail to become usable: the device
    answers and verifies, but never actually reaches listening mode.
    """
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")
    fake_transport = FakeTransport()
    monkeypatch.setattr(
        api_module.serialx,  # type: ignore[attr-defined]
        "create_serial_connection",
        AsyncMock(return_value=(fake_transport, Mock())),
    )
    monkeypatch.setattr(api, "verify_device", AsyncMock(return_value=True))
    monkeypatch.setattr(api, "_enter_listening_mode", AsyncMock(return_value=False))

    result = await api.connect()

    assert result is False
    assert api._is_connected is False
    assert api._transport is None
    assert fake_transport.is_closing() is True
    await api.disconnect()


async def test_connect_closes_transport_when_cancelled_after_opening_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: cancelling a connect() that already opened a
    transport but has not finished verifying/listening/fetching the hub ID
    yet must not leave that transport open.

    This is exactly what can happen when disconnect() (an unload/reload)
    or a newer start_connecting() attempt cancels an in-flight connect():
    without this, the real serial port stays open with nothing left
    referencing it, invisible to any later connect attempt.
    """
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")
    fake_transport = FakeTransport()
    monkeypatch.setattr(
        api_module.serialx,  # type: ignore[attr-defined]
        "create_serial_connection",
        AsyncMock(return_value=(fake_transport, Mock())),
    )

    reached_verify = asyncio.Event()

    async def hang_in_verify() -> bool:
        reached_verify.set()
        await asyncio.sleep(100)
        return True

    monkeypatch.setattr(api, "verify_device", hang_in_verify)

    task = asyncio.ensure_future(api.connect())
    await asyncio.wait_for(reached_verify.wait(), timeout=1)
    assert api._transport is fake_transport  # type: ignore[comparison-overlap]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert api._transport is None
    assert api._protocol is None
    assert api._is_connected is False
    assert fake_transport.is_closing() is True


async def test_start_connecting_creates_a_tracked_task(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start_connecting() is the one place that fires connect() as a
    background task, so disconnect() (or a later start_connecting() call)
    always has a single task it can find and cancel.
    """
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")
    monkeypatch.setattr(api, "connect", AsyncMock(return_value=True))

    task = api.start_connecting()

    assert api._connect_task is task
    assert await task is True


async def test_start_connecting_cancels_a_previous_still_running_attempt(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most one connect() may ever be in flight. Starting a new attempt
    (for instance a scheduled reconnect firing while the very first
    connect from setup is still hanging) must cancel the old one rather
    than let both run concurrently against the same serial port.
    """
    api = SchellenbergUsbApi(hass, "/dev/fake-schellenberg")

    async def hang_connect() -> bool:
        await asyncio.sleep(100)
        return True

    monkeypatch.setattr(api, "connect", hang_connect)

    first_task = api.start_connecting()
    await asyncio.sleep(0)
    second_task = api.start_connecting()

    assert api._connect_task is second_task
    assert first_task is not second_task
    with pytest.raises(asyncio.CancelledError):
        await first_task

    # Clean up the still-pending second task rather than leak it past the
    # test - nothing here is meant to exercise its own completion.
    second_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second_task


async def test_send_command_writes_ascii_with_crlf_terminator(
    connected_api: SchellenbergUsbApi,
) -> None:
    assert await connected_api.send_command("!?") is True
    assert written(connected_api) == [b"!?\r\n"]


async def test_control_blind_rejects_an_invalid_action(
    connected_api: SchellenbergUsbApi,
) -> None:
    assert await connected_api.control_blind("10", "99", device_id="ABCDEF") is False
    assert written(connected_api) == []


async def test_control_blind_is_blocked_while_disconnected(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._is_connected = False

    assert (
        await connected_api.control_blind("10", CMD_STOP, device_id="ABCDEF") is False
    )
    assert written(connected_api) == []


async def test_regular_commands_still_fully_serialize_through_the_transmit_lock(
    connected_api: SchellenbergUsbApi,
) -> None:
    """The normal lock logic must stay completely intact for regular commands."""
    await connected_api._transmit_lock.acquire()
    task = asyncio.ensure_future(connected_api.send_command("!?"))
    try:
        await asyncio.sleep(0)  # let the task run up to the lock and block
        assert not task.done()
        assert written(connected_api) == []
    finally:
        connected_api._transmit_lock.release()

    assert await task is True
    assert written(connected_api) == [b"!?\r\n"]


async def test_control_blind_sends_one_direct_unlocked_write(
    connected_api: SchellenbergUsbApi,
) -> None:
    """control_blind() must reach the wire immediately, never queued behind the lock.

    Regression: confirmed against real hardware that routing a blind move
    through the transmit lock and busy-retry cycle, while stop went through
    a separate lock-bypassing path, let the two fight over the stick's one
    RF transmitter - a move's own busy-retry could still be resending its
    payload seconds after a stop had already gone out, and on exhausting its
    retries would latch a busy fault that had nothing to do with the stop.
    control_blind() now writes directly, holding the transmit lock for
    nothing and never becoming eligible for that retry cycle in the first
    place - proven here by a held lock not blocking it at all.
    """
    await connected_api._transmit_lock.acquire()
    try:
        result = await asyncio.wait_for(
            connected_api.control_blind("10", CMD_STOP, device_id="ABCDEF"),
            timeout=1,
        )
    finally:
        connected_api._transmit_lock.release()

    assert result is True
    expected = f"{CMD_TRANSMIT}109{CMD_STOP}0000\r\n".encode("ascii")
    assert written(connected_api) == [expected]


async def test_control_blind_updates_last_transmit_source(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression: unlike send_command(), control_
    blind() used to never update _last_transmit_source at all - it writes
    straight to the transport instead of going through send_command() (see
    this class's own docstring above for why). Diagnostic/log-attribution
    only: a t1/t0 arriving after this write would log, and self-heal
    _busy_latched under, whatever the *previous* caller's source was,
    rather than this one's.
    """
    connected_api._last_transmit_source = "internal"

    await connected_api.control_blind(
        "10", CMD_UP, device_id="ABCDEF", source="developer_tools"
    )

    assert connected_api._last_transmit_source == "developer_tools"


async def test_control_blind_does_not_enter_the_busy_retry_cycle(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A blind move must never be retried or latch a busy fault on tE.

    This link gives no delivery confirmation for a move to begin with (the
    USB stick's t1/t0/tE responses report only its own transmitter state,
    never what the motor did), so there is nothing worth retrying for open,
    close, or stop: control_blind() writes once, straight to the transport,
    and never sets _pending_retry_command - a tE that follows it must be a
    no-op, not the start of a multi-second retry-then-latch sequence.
    """
    assert await connected_api.control_blind("10", CMD_UP, device_id="ABCDEF") is True
    assert len(written(connected_api)) == 1

    connected_api._handle_message("tE")

    assert connected_api._retry_task is None
    assert connected_api.busy_latched is False
    assert len(written(connected_api)) == 1


async def test_busy_retry_has_no_limit_and_keeps_going(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stick that stays busy is retried forever - never abandoned.

    Uses a raw transmit sent through send_command() rather than
    control_blind() - a blind move never enters this cycle at all (see
    test_control_blind_does_not_enter_the_busy_retry_cycle below); this
    test is about the generic machinery that teach/pairing/raw-transmit
    still rely on. Sends far more "tE" replies in a row than the old
    3-attempt cap ever allowed, and checks that none of them abandon the
    command or latch a busy fault - only the stick itself answering
    cleanly (t0/t1), or a disconnect, ends this.

    Regression: Home Assistant's task factories start a created task
    "eagerly" - it runs synchronously up to its first real suspension point
    before async_create_task() even returns the Task object. When nothing
    inside _retry_command_after_delay actually suspends (as here, where
    asyncio.sleep is mocked to resolve instantly and the transmit lock and
    transmitter-idle event are both immediately available), the whole retry
    - including its own `finally: self._retry_task = None` - runs to
    completion before that assignment line. Overwriting self._retry_task
    unconditionally afterwards would then stomp that already-finished
    cleanup and leave a stale, already-done Task sitting in self._retry_task
    forever instead of None - which is exactly what would make each
    successive "tE" below see a not-yet-done task and skip its retry.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    assert await connected_api.send_command(f"{CMD_TRANSMIT}109{CMD_UP}0000") is True
    assert len(written(connected_api)) == 1

    attempts = 10  # comfortably past the old TRANSMIT_MAX_RETRIES of 3
    for _ in range(attempts):
        connected_api._handle_message("tE")

    assert connected_api.busy_latched is False
    assert connected_api._pending_retry_command == f"{CMD_TRANSMIT}109{CMD_UP}0000"
    assert connected_api._retry_task is None
    assert connected_api._retry_count == attempts
    # The initial write, plus one resend per "tE" - none of them abandoned.
    assert len(written(connected_api)) == 1 + attempts


async def test_busy_retry_scheduled_message_logs_at_debug_even_for_developer_tools(
    connected_api: SchellenbergUsbApi,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The "will retry" message must stay at DEBUG, unlike its two siblings.

    The other two branches below this one in _handle_message - "no pending
    command to retry" and the ambiguous-conflict skip - still escalate to
    WARNING for a developer_tools/service source (DIAGNOSTIC_TRANSMIT_SOURCES),
    same as before. This one must not: a busy stick retrying itself back to
    healthy is the normal, expected case under the no-limit retry policy
    (see test_busy_retry_has_no_limit_and_keeps_going), not something worth
    surfacing by default regardless of what triggered the transmission -
    only someone already watching debug logs needs to see each attempt.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.api")

    assert (
        await connected_api.send_command(
            f"{CMD_TRANSMIT}109{CMD_UP}0000", source="developer_tools"
        )
        is True
    )

    connected_api._handle_message("tE")

    retry_records = [
        record
        for record in caplog.records
        if "command retry in 100ms" in record.message
    ]
    assert len(retry_records) == 1
    assert retry_records[0].levelno == logging.DEBUG


async def test_a_stick_accepting_a_transmission_resets_the_retry_count(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A "t1" (transmit accepted) marks the stick as no longer stuck.

    Only the retry count is this test's concern - busy_latched is a
    separate flag that t1 never touches (see _handle_message: only t0,
    the matching completion ACK, clears it). A trailing
    `assert busy_latched is False` used to sit here too, but busy_latched
    was never True in this scenario to begin with (only one "tE", far
    under the retry limit), so that assertion was trivially true and
    wrongly implied t1 was responsible for clearing it. The real
    self-healing behaviour - busy_latched flipping from True back to
    False - is covered on its own by
    test_t0_self_heals_busy_latched_without_a_disconnect below.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    await connected_api.send_command(f"{CMD_TRANSMIT}109{CMD_UP}0000")
    connected_api._handle_message("tE")
    assert connected_api._retry_count == 1

    connected_api._handle_message("t1")

    assert connected_api._retry_count == 0


async def test_t0_resets_the_last_transmit_source_to_internal(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A completed ACK cycle ("t0") must not leave a stale source behind.

    Otherwise later, unrelated t1/t0/tE traffic would keep being logged
    (or not logged) under a source that has nothing to do with it - see
    the comment above this branch in _handle_message.
    """
    assert (
        await connected_api.send_command(
            f"{CMD_TRANSMIT}109{CMD_UP}0000", source="developer_tools"
        )
        is True
    )
    assert connected_api._last_transmit_source == "developer_tools"

    connected_api._handle_message("t0")

    assert connected_api._last_transmit_source == "internal"


async def test_t0_self_heals_busy_latched_without_a_disconnect(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A stick that later answers cleanly must clear a stale busy latch.

    test_handle_connection_lost_resets_retry_and_busy_state already covers
    the reset-on-disconnect path; this covers the other way busy_latched
    comes back down - the stick simply recovering on its own and
    completing a transmission normally, with no disconnect in between.

    busy_latched is set directly rather than produced through a real
    failure path: a "tE" busy reply no longer sets it at all now that the
    retry has no limit (see test_busy_retry_has_no_limit_and_keeps_going),
    so the only remaining way to latch it is an idle-wait timeout in
    teach_motor/send_raw_transmit/pairing - already covered on its own by
    test_teach_motor_latches_busy_when_ack_wait_times_out below. This test
    is only about what t0 does once busy_latched is already True, not
    about how it got there.
    """
    connected_api._busy_latched = True

    connected_api._handle_message("t0")

    assert connected_api.busy_latched is False


def test_handle_connection_lost_resets_retry_and_busy_state(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._pending_retry_command = f"{CMD_TRANSMIT}10900000"
    connected_api._busy_latched = True
    connected_api._retry_count = 2
    connected_api._transmitter_active = True
    connected_api._transmitter_idle.clear()

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )

    assert connected_api.is_connected is False
    assert connected_api.busy_latched is False
    assert connected_api._retry_count == 0
    assert connected_api._pending_retry_command is None
    assert connected_api.transmitter_active is False
    assert connected_api._transmitter_idle.is_set() is True
    # A reconnect was scheduled as a result; don't leave it pending past
    # the end of the test.
    connected_api._cancel_scheduled_reconnect()


async def test_disconnect_cancels_a_pending_retry_task(
    connected_api: SchellenbergUsbApi,
) -> None:
    retry_task = asyncio.ensure_future(asyncio.sleep(100))
    connected_api._retry_task = retry_task

    await connected_api.disconnect()

    assert connected_api._retry_task is None
    with pytest.raises(asyncio.CancelledError):
        await retry_task


async def test_disconnect_cancels_a_pending_connect_task(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Mirrors test_disconnect_cancels_a_pending_retry_task for _connect_task.

    Regression guard: an unload/reload racing the very first connect a
    fresh config entry starts in the background used to leave that
    connect() attempt running untracked - nothing could cancel it, so it
    could finish after "unload" and leave a live serial connection open
    with no config entry left referencing it.
    """

    async def _hang() -> bool:
        await asyncio.sleep(100)
        return True

    connect_task = asyncio.ensure_future(_hang())
    connected_api._connect_task = connect_task

    await connected_api.disconnect()

    assert connected_api._connect_task is None
    with pytest.raises(asyncio.CancelledError):
        await connect_task


async def test_handle_connection_lost_also_unblocks_a_waiting_move_retry(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A move retry loop parked on _move_ack_event must not wait out the
    full MOVE_ACK_TIMEOUT just because the port died.

    Mirrors test_handle_connection_lost_resets_retry_and_busy_state above,
    but for control_blind_with_retry()'s own, deliberately separate state
    (see _move_lock's comment in __init__) rather than send_command()'s.
    Set up by hand, exactly as that test sets up _pending_retry_command
    etc. by hand, rather than by actually running control_blind_with_retry()
    as a task - this is only about handle_connection_lost()'s own cleanup,
    which test_control_blind_with_retry_wakes_promptly_on_connection_lost
    below exercises end-to-end through a real task.
    """
    token = object()
    connected_api._moves_in_progress[("ABCDEF", "10")] = {token}
    connected_api._move_awaiting_ack = True
    connected_api._move_ack_result = None

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )

    assert connected_api._move_ack_event.is_set() is True
    assert connected_api._move_ack_result is False
    assert connected_api._moves_in_progress == {}
    # Not {} any more - see handle_connection_lost()'s own comment at its
    # _move_cancel_requested snapshot: a token still in _moves_in_progress
    # at disconnect time is now treated as cancelled, the same as every
    # other device's own in-flight tokens, instead of this dict being
    # blindly wiped alongside _moves_in_progress.
    assert connected_api._move_cancel_requested == {("ABCDEF", "10"): {token}}
    connected_api._cancel_scheduled_reconnect()


async def test_disconnect_also_unblocks_a_waiting_move_retry(
    connected_api: SchellenbergUsbApi,
) -> None:
    """disconnect()'s own copy of the same cleanup as the test above."""
    token = object()
    connected_api._moves_in_progress[("ABCDEF", "10")] = {token}
    connected_api._move_awaiting_ack = True
    connected_api._move_ack_result = None

    await connected_api.disconnect()

    assert connected_api._move_ack_event.is_set() is True
    assert connected_api._move_ack_result is False
    assert connected_api._moves_in_progress == {}
    # See the sibling handle_connection_lost() test above for why this is
    # no longer {}.
    assert connected_api._move_cancel_requested == {("ABCDEF", "10"): {token}}


def test_handle_connection_lost_clears_the_last_received_message_cache(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression: every other piece of per-connection
    state has long been cleared here (see
    test_handle_connection_lost_resets_retry_and_busy_state and
    test_handle_connection_lost_also_unblocks_a_waiting_move_retry above) -
    this cache of the latest frame per status identity previously was not,
    so a stale pre-reconnect frame could linger in diagnostics forever.
    """
    connected_api._last_received_messages[("ABCDEF", "10")] = {"command": "01"}

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )

    assert connected_api._last_received_messages == {}
    connected_api._cancel_scheduled_reconnect()


async def test_disconnect_clears_the_last_received_message_cache(
    connected_api: SchellenbergUsbApi,
) -> None:
    """disconnect()'s own copy of the same cleanup as the test above."""
    connected_api._last_received_messages[("ABCDEF", "10")] = {"command": "01"}

    await connected_api.disconnect()

    assert connected_api._last_received_messages == {}


# ---------------------------------------------------------------------------
# control_blind_with_retry()/cancel_pending_move(): the real one-at-a-time
# serialization fix for blind moves (open/close). control_blind() itself
# (used directly by stop, and by this method for each of its own attempts)
# stays exactly as covered above - one unlocked, unretried write. What is
# new here is the lock held across a whole write-then-retry-until-accepted
# cycle, and the cooperating cancellation hook stop uses to end a loop
# that's still retrying for its own blind.
# ---------------------------------------------------------------------------


async def _run_until(
    condition: Callable[[], bool], *, max_iterations: int = 100
) -> None:
    """Pump the event loop until `condition()` is true.

    control_blind_with_retry() runs as a genuinely separate asyncio.Task
    (unlike send_command()'s own retry, which Home Assistant's eager task
    factory runs synchronously to completion inside _handle_message()
    itself before that call even returns - see
    test_busy_retry_has_no_limit_and_keeps_going's own docstring above).
    Waking it (an Event.set()) only schedules it to resume; it then needs
    a handful of real event-loop iterations - through asyncio.wait_for's
    own internal task-wrapping, not just one - to actually act on that.
    How many is an implementation detail of asyncio itself, not part of
    control_blind_with_retry()'s own contract and not worth pinning down
    exactly, so this polls instead of hard-coding a tick count.
    """
    for _ in range(max_iterations):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError(
        f"condition not met after {max_iterations} event-loop iterations"
    )


async def test_control_blind_with_retry_rejects_a_non_move_action(
    connected_api: SchellenbergUsbApi,
) -> None:
    """CMD_STOP (or anything else) must never enter this retry cycle.

    See control_blind_with_retry()'s own docstring: stop has to stay
    exactly as instant and unretried as control_blind() itself - this
    method exists only for async_open_cover()/async_close_cover().
    """
    assert (
        await connected_api.control_blind_with_retry("10", CMD_STOP, device_id="ABCDEF")
        is False
    )
    assert written(connected_api) == []


async def test_control_blind_with_retry_succeeds_on_first_accept(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resend disabled: this test is only about the first-accept return
    value, not the resend mechanism - leaving it enabled would spawn its
    detached background task (see _send_move_resends_and_cleanup()) on a
    real, unpatched MOVE_COMMAND_RESEND_DELAY_SECONDS with nothing in this
    test ever awaiting it, which would outlive the test as a lingering
    timer.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await asyncio.sleep(0)  # let it reach the write and park on the ack wait
    assert len(written(connected_api)) == 1

    connected_api._handle_message("t1")

    assert await asyncio.wait_for(task, timeout=1) is True


async def test_control_blind_with_retry_sends_two_extra_resends_after_being_accepted(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MOVE_COMMAND_EXTRA_RESENDS: two extra best-effort move frames.

    Mirrors test_control_blind_stop_sends_two_extra_resends_after_being_
    accepted above for the move side - see MOVE_COMMAND_EXTRA_RESENDS's
    own comment in const.py for why this exists at all (the same
    zero-end-to-end-delivery-confirmation gap as the stop side), and for
    the one way it is not quite as unconditionally safe as that side's
    version.

    These two resends now fire from a detached background task spawned
    the moment the primary write is accepted (see
    _send_move_resends_and_cleanup()), rather than inline before
    control_blind_with_retry() itself returns - see
    test_control_blind_with_retry_returns_before_its_own_resends_finish
    right below for that part of the fix in isolation. task
    resolving True here is therefore no longer proof the resends have
    already gone out too; this test now explicitly waits for that
    separate background task via hass.async_block_till_done() before
    counting the writes.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # A bare `return None` never actually yields to the event loop -
        # see test_control_blind_with_retry_retries_on_busy_with_no_
        # attempt_limit's own comment on this exact pitfall; that would
        # error out of _run_until below, never reaching this test's real
        # assertions.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted

    assert await asyncio.wait_for(task, timeout=1) is True
    # The resends now run in their own detached task (see this test's own
    # docstring) - wait for it the idiomatic hass way rather than assuming
    # it already ran just because the call above returned.
    await connected_api.hass.async_block_till_done()
    # The primary move write plus two extra, best-effort resends - all
    # three plain CMD_UP writes for the same device, since control_blind()
    # itself never waits for or reacts to a reply (see its own docstring).
    assert len(written(connected_api)) == 3


async def test_control_blind_with_retry_honors_a_per_call_move_resends_override(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """move_resends overrides MOVE_COMMAND_EXTRA_RESENDS for this one call -
    cover.py's own per-blind CONF_MOVE_RESENDS override (config_flow.py's
    edit step), threaded through to _send_move_resends_and_cleanup(). The
    global constant is deliberately left at its real value (2) here, only
    the override is set to 1, so a count equal to the override rather than
    the global proves this call's own argument is what's actually read.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry(
            "10", CMD_UP, device_id="ABCDEF", move_resends=1
        )
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted

    assert await asyncio.wait_for(task, timeout=1) is True
    await connected_api.hass.async_block_till_done()
    # The primary write plus exactly one resend - not MOVE_COMMAND_EXTRA_
    # RESENDS' own two, which the override above must take precedence over.
    assert len(written(connected_api)) == 2


async def test_control_blind_with_retry_honors_a_per_call_move_resend_delay_override(
    connected_api: SchellenbergUsbApi,
) -> None:
    """move_resend_delay overrides MOVE_COMMAND_RESEND_DELAY_SECONDS for
    this one call's own resend - cover.py's own per-blind CONF_MOVE_
    RESEND_DELAY override (config_flow.py's edit step), threaded through
    to _send_move_resends_and_cleanup(). Uses a real, short override
    (0.2s) with the real, unpatched MOVE_COMMAND_RESEND_DELAY_SECONDS
    (0.9s) left alone, mirroring test_control_blind_with_retry_returns_
    before_its_own_resends_finish's own reasoning for using wall-clock
    time rather than an asyncio.sleep monkeypatch - an instant-sleep
    patch could not tell "waited out the override" apart from "waited
    out the real global constant instead".
    """
    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry(
            "10", CMD_UP, device_id="ABCDEF", move_resends=1, move_resend_delay=0.2
        )
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    accepted_at = time.monotonic()
    connected_api._handle_message("t1")  # the primary move write is accepted

    assert await asyncio.wait_for(task, timeout=1) is True
    # async_block_till_done(), not _run_until() (which only pumps ready
    # callbacks, nowhere near enough real time for a genuine 0.2s timer to
    # fire): this actually waits through the detached resend task's own
    # real sleep, the same way other tests here wait out that same task.
    # The elapsed bound below then proves the 0.2s override - comfortably
    # past it, but well under the real MOVE_COMMAND_RESEND_DELAY_SECONDS
    # this call left unpatched - actually governed the wait, not the
    # global constant.
    await connected_api.hass.async_block_till_done()
    elapsed = time.monotonic() - accepted_at
    assert len(written(connected_api)) == 2
    assert 0.15 < elapsed < MOVE_COMMAND_RESEND_DELAY_SECONDS


async def test_control_blind_with_retry_skips_the_resend_once_a_real_move_echo_arrives(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed motor-move echo makes the remaining resends unnecessary.

    Companion to test_control_blind_with_retry_sends_two_extra_resends_
    after_being_accepted above, mirroring control_blind_stop()'s own
    _stop_confirmed_at precedent (test_control_blind_stop_skips_resends_
    once_a_real_stop_frame_arrives) on the move side: those two resends
    exist only to cover for a *lost* primary move frame; once this
    blind's own real "ss" STARTED_MOVING status frame for this exact
    direction has actually arrived, the motor is independently known to
    have received it already, so firing the remaining resends anyway
    would just be redundant RF traffic on an already-busy shared
    transmitter. register_entity() below gives this device_id a status
    identity to receive that frame on - a plain device_id with none
    registered is exactly the scenario the test above exercises, which
    still passes unchanged (asserts all three writes), so this is
    additive, not a replacement.

    Absent such an echo, both resends still fire regardless; that
    unchanged path is exactly what the sibling test above already covers.
    """
    connected_api.register_entity("ABCDEF", "10", "Test Blind")
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # See the matching comment on the sibling test above for why a
        # bare `return None` would never let this task actually run.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted
    # The motor's own real echo, independent of and after that stick
    # accept - see _move_echo_confirmed_at's own comment in api.py.
    connected_api._handle_message("ss" + "10" + "ABCDEF" + CMD_UP + "00000000")

    assert await asyncio.wait_for(task, timeout=1) is True
    await connected_api.hass.async_block_till_done()
    # Neither best-effort resend fired - just the one, already-confirmed
    # primary write.
    assert len(written(connected_api)) == 1


async def test_control_blind_with_retry_resend_ignores_echo_for_opposite_direction(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Down echo must never be read as confirming an Up resend loop (or
    vice versa) - see _move_echo_confirmed_at's own comment in api.py for
    why it is keyed by (device_id, command), not just device_id. Without
    that direction check, a Down echo arriving for an unrelated, later
    command on the same device could silently cancel an in-flight Up
    resend that still needs to go out, the mirror-image mistake of the
    skip the sibling test above exists to prove actually works.
    """
    connected_api.register_entity("ABCDEF", "10", "Test Blind")
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted
    # A genuine echo, but for the *other* direction - must not be read as
    # confirming this Up resend loop.
    connected_api._handle_message("ss" + "10" + "ABCDEF" + CMD_DOWN + "00000000")

    assert await asyncio.wait_for(task, timeout=1) is True
    await connected_api.hass.async_block_till_done()
    # Both best-effort resends still fired - the Down echo above does not
    # count as confirmation for this Up move.
    assert len(written(connected_api)) == 3


async def test_control_blind_with_retry_returns_before_its_own_resends_finish(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: control_blind_with_retry() must return True the
    moment its primary write is accepted, not only after
    MOVE_COMMAND_EXTRA_RESENDS' own resends as well.

    async_open_cover()/async_close_cover() (cover.py) stamp
    _move_start_time and start position tracking only once this call
    returns, so blocking that return for an extra
    MOVE_COMMAND_EXTRA_RESENDS * MOVE_COMMAND_RESEND_DELAY_SECONDS
    seconds after the primary write is already accepted would push back
    the very baseline the whole move's own elapsed-time tracking
    measures from - throwing off every position estimate for the move.

    Uses a real (small) MOVE_COMMAND_RESEND_DELAY_SECONDS rather than the
    sibling tests' own asyncio.sleep monkeypatch, specifically so elapsed
    wall-clock time can tell "returned before the resends" apart from
    "returned after them" - a sleep patched to instant cannot, since it
    would make the old, blocking behavior look just as fast as this fix.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_RESEND_DELAY_SECONDS", 0.2)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    accepted_at = time.monotonic()
    connected_api._handle_message("t1")  # the primary move write is accepted

    assert await asyncio.wait_for(task, timeout=1) is True
    elapsed = time.monotonic() - accepted_at
    # The full resend budget is MOVE_COMMAND_EXTRA_RESENDS (2) *
    # MOVE_COMMAND_RESEND_DELAY_SECONDS (0.2) = 0.4s - returning in well
    # under that (a generous but still tight bound) proves this did not
    # wait out even one resend's own delay, let alone both.
    assert elapsed < 0.1

    # Let the detached resend task actually finish before the test ends,
    # rather than leaving its own (now real, if short) delay pending past
    # this test - same reasoning as every other test here that touches
    # hass.async_block_till_done().
    await connected_api.hass.async_block_till_done()


async def test_control_blind_with_retry_logs_the_transmitter_wait_before_writing(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The new log line must report a real, measured wait, not a fixed
    ~0s regardless of what actually happened.

    Time spent queued behind another blind's own transmission before
    this call's primary write can go out at all directly affects the
    blind's final position, so it needs to be visible on its own rather
    than only reconstructable by hand-diffing separate log lines.
    Mirrors test_control_blind_stop_logs_the_transmitter_wait_before_
    writing below for the stop side.

    Resend disabled - irrelevant to this log line, which fires once,
    before the primary write, and disabling it keeps this test from
    paying MOVE_COMMAND_RESEND_DELAY_SECONDS' own real delay for
    nothing.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.api")

    connected_api._handle_message("t1")  # wire busy with another transmission

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []

    await asyncio.sleep(0.05)  # a real, measurable wait on the busy wire

    connected_api._handle_message("t0")  # wire clears
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted
    assert await asyncio.wait_for(task, timeout=1) is True

    wait_records = [
        record
        for record in caplog.records
        if "Move command transmitting after waiting" in record.message
    ]
    assert len(wait_records) == 1
    assert wait_records[0].levelno == logging.INFO
    assert "device_id=ABCDEF" in wait_records[0].message
    assert "action=" in wait_records[0].message
    logged_wait = float(wait_records[0].message.split("waiting ")[1].split("s for")[0])
    assert logged_wait >= 0.04


async def test_control_blind_with_retry_logs_exactly_once_despite_a_busy_bounce(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A "tE" busy bounce before eventual acceptance must produce exactly
    one log line, not one per attempt.

    The log is emitted only once self._move_ack_result actually reads
    True for a given attempt, by snapshotting the wait into a local
    right after the write that is confirmed accepted - not from inside
    the retry loop on every iteration. This drives a genuine
    "tE"-then-accept sequence - not a mocked stand-in - and confirms
    exactly one line comes out despite two real writes.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # A bare `return None` would not actually yield to the event loop -
        # see test_control_blind_with_retry_retries_on_busy_with_no_attempt_
        # limit's own comment on this exact pitfall.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.api")

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("tE")  # first attempt bounced busy
    await _run_until(lambda: len(written(connected_api)) == 2)  # retried

    connected_api._handle_message("t1")  # second attempt accepted
    assert await asyncio.wait_for(task, timeout=1) is True

    wait_records = [
        record
        for record in caplog.records
        if "Move command transmitting after waiting" in record.message
    ]
    assert len(wait_records) == 1
    assert "device_id=ABCDEF" in wait_records[0].message


async def test_control_blind_with_retry_skips_the_resend_once_a_stop_is_requested(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop requested for this device_id during the resend's own delay
    must suppress it, not fire it anyway a moment later and undo it.

    See the cancellation check inside _send_move_resends_and_cleanup()'s
    own resend loop (control_blind_with_retry()'s detached background
    task - see its own docstring), and MOVE_COMMAND_EXTRA_RESENDS's own
    comment in const.py, for the real case this protects: a brand new
    async_stop_cover() call
    (UI/automation/Alexa), or the auto-stop-at-target branch of an
    *earlier*, still-live move this call's own write was only ever a
    redundant piggyback onto, both call cancel_pending_move() for this
    exact device_id as their very first action - a resend that never
    checked for that would fire anyway on its own fixed schedule and
    silently restart the motor right after a legitimate stop landed.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary move write is accepted
    # Requested here, before this test coroutine yields control even once,
    # so it is deterministically visible to the task by the time its own
    # resend loop checks it below - not a real race against the task's own
    # timing, which the other new test above already covers on its own.
    connected_api.cancel_pending_move("ABCDEF", "10")

    assert await asyncio.wait_for(task, timeout=1) is True
    # The resend loop itself now runs inside a detached task (see
    # _send_move_resends_and_cleanup()) rather than inline before this
    # same return - let it actually run far enough to observe (or skip)
    # its own cancellation check, rather than asserting before it has even
    # had a chance to.
    await connected_api.hass.async_block_till_done()
    # Only the primary write - the resend was skipped, not merely delayed.
    assert len(written(connected_api)) == 1


async def test_control_blind_with_retry_still_cancellable_after_its_own_return(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop requested only *after* control_blind_with_retry() has
    already returned must still suppress whichever of the detached
    resend task's own resends have not fired yet - including the first,
    not merely later ones.

    The sibling test above only ever requests its cancellation before
    control_blind_with_retry() itself has even resumed from the ack, so
    move_call_token's own continued registration in _moves_in_progress
    across that method's own return is never genuinely exercised there.
    This test instead lets control_blind_with_retry() run all the way to
    its own `return True` first - proving, by that return actually
    happening, that the resend_task_spawned branch was taken, which defers
    move_call_token's own cleanup to _send_move_resends_and_cleanup()
    rather than control_blind_with_retry()'s own `finally` - and only then
    calls cancel_pending_move().

    control_blind_with_retry() is awaited directly here - a plain
    coroutine, never wrapped in its own Task - so this test resumes in
    the exact same tick that call itself returns in, with no extra
    event-loop hop that would let the eagerly-started resend task sneak
    in ahead of it and send a resend before the assertions below run.
    (The ack is still delivered concurrently, by a small helper that
    does need its own Task, since something has to run while the main
    call sits parked on the ack-wait - but it is *that* Task, not the
    call this test actually cares about, and awaiting an
    already-finished Task back here does not yield to the loop at all.)

    move_call_token staying in _moves_in_progress for exactly this gap
    is what cancel_pending_move() here needs in order to find anything
    to snapshot in the first place - cleaning it up immediately on
    return would make this cancellation silently no-op instead.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    async def deliver_ack_once_written() -> None:
        await _run_until(lambda: len(written(connected_api)) == 1)
        connected_api._handle_message("t1")  # the primary move write is accepted

    ack_deliverer = asyncio.ensure_future(deliver_ack_once_written())

    assert (
        await connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
        is True
    )
    await ack_deliverer
    # The gap this test is about is real: control_blind_with_retry() has
    # already returned, yet its own token has not been cleaned up yet -
    # deferred to the detached resend task instead.
    assert len(connected_api._moves_in_progress.get(("ABCDEF", "10"), ())) == 1
    # Genuinely still just the primary write: awaited directly rather
    # than through a separate Task, this resumed in the same tick
    # control_blind_with_retry() itself returned in, before the eagerly-
    # started resend task got a turn to resume past its own first sleep.
    assert len(written(connected_api)) == 1

    connected_api.cancel_pending_move("ABCDEF", "10")

    await connected_api.hass.async_block_till_done()
    # Still just the primary write - this cancellation, requested right
    # after control_blind_with_retry() returned, reached the resend task
    # before its *first* resend this time, not merely its second.
    assert len(written(connected_api)) == 1
    assert connected_api._moves_in_progress == {}
    assert connected_api._move_cancel_requested == {}


async def test_control_blind_with_retry_retries_on_busy_with_no_attempt_limit(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stick that keeps saying busy is retried regardless of how many
    attempts that takes, same no-attempt-limit policy as send_command()'s
    own busy-retry cycle (see test_busy_retry_has_no_limit_and_keeps_going
    in the section above) - independent machinery, same policy. Sends far
    more "tE" replies in a row than would matter in practice, to prove
    none of them on their own give up.

    Elapsed time, unlike attempt count, IS bounded - see
    test_control_blind_with_retry_gives_up_after_the_overall_timeout right
    below. This test's own attempts stay well inside that budget: the
    patched-instant asyncio.sleep below only skips real delay, never
    advances time.monotonic(), so MOVE_RETRY_OVERALL_TIMEOUT is never in
    reach here however many attempts run.

    Resend disabled: this test is about the busy-retry attempt count, not
    the resend mechanism - leaving it enabled would spawn its own detached
    background task (see _send_move_resends_and_cleanup()) on the one
    eventual accept below, with nothing here ever awaiting it.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # A bare `return None` (the pattern the other retry tests above
        # use) never actually yields to the event loop, which is fine for
        # them - send_command()'s retry runs synchronously to completion
        # inside _handle_message() itself (see _run_until's own docstring)
        # - but control_blind_with_retry() below is a genuinely separate
        # task that needs real event-loop iterations to make progress, so
        # this still yields once via the real sleep(0), just with no
        # actual delay.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)

    def written_count_reached(expected: int) -> Callable[[], bool]:
        # A plain `lambda: len(written(connected_api)) == 1 + attempt`
        # inside the loop below would close over the loop variable `attempt`
        # itself, seeing whatever it has become by the time _run_until()
        # actually calls it rather than its value on that iteration -
        # `expected` here is instead a fresh parameter binding on every
        # call, one per iteration, not a loop variable at all.
        return lambda: len(written(connected_api)) == expected

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    attempts = 10
    for attempt in range(1, attempts + 1):
        connected_api._handle_message("tE")
        await _run_until(written_count_reached(1 + attempt))

    assert not task.done()

    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task, timeout=1) is True


class _FakeClock:
    """A controllable stand-in for time.monotonic().

    Mirrors tests/test_cover.py's identical helper: control_blind_with_
    retry()'s overall-timeout check only cares about *elapsed* time, so a
    fake clock that advances only when the test tells it to reproduces
    that deterministically and instantly, without any real waiting - a
    patched-instant asyncio.sleep (see instant_sleep just above) skips
    real delay but never advances time.monotonic() on its own.
    """

    def __init__(self, start: float = 1_000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


async def test_control_blind_with_retry_gives_up_after_the_overall_timeout(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Elapsed time is bounded even though attempt count is not.

    See MOVE_RETRY_OVERALL_TIMEOUT's own comment: a hub-wide _move_lock
    held open-endedly by one persistently busy/unresponsive blind would
    otherwise block every other blind's own open/close behind it - a new
    coupling between blinds that control_blind() alone, always instant
    and independent, never had. The deadline is only checked once per
    loop iteration (same as cancellation - see control_blind_with_
    retry()'s own docstring), so this jumps the clock straight past it in
    one step rather than simulating real elapsed time, then feeds one
    more "tE" to wake the loop and let it notice on its next pass.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    clock.advance(api_module.MOVE_RETRY_OVERALL_TIMEOUT + 1.0)
    connected_api._handle_message("tE")

    assert await asyncio.wait_for(task, timeout=1) is False
    # No further write was attempted once the deadline had passed.
    assert len(written(connected_api)) == 1
    assert connected_api.busy_latched is True


async def test_control_blind_with_retry_gives_up_while_still_waiting_for_the_lock(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The overall timeout must also bound acquire() itself, not only the
    wait-for-idle/write/ack cycle that runs after it is granted.

    Regression: that acquire() used to be a bare `await self._move_lock.
    acquire()`, outside any timeout - so a move stuck behind a long enough
    queue for the lock could block indefinitely, well past
    MOVE_RETRY_OVERALL_TIMEOUT, before ever reaching the deadline check
    above that is supposed to bound it. Reproduced here by having the test
    itself hold _move_lock for the call's whole duration, so it can only
    ever finish through the new acquire()-level timeout, never by actually
    being granted the lock.

    MOVE_RETRY_OVERALL_TIMEOUT is patched down to a short but non-zero
    value, not faked via _FakeClock like the test above: this path's
    timeout is enforced by asyncio.wait_for's own real-time timer (see
    test_control_blind_with_retry_treats_a_silent_ack_timeout_like_busy's
    docstring on why patched-instant sleep/a clock jump cannot substitute
    for that), so it needs real elapsed time to fire - and zero would
    instead trip the plain `time.monotonic() >= retry_deadline` check
    above on the very first pass, before this call ever reaches the new
    timeout at all.
    """
    monkeypatch.setattr(api_module, "MOVE_RETRY_OVERALL_TIMEOUT", 0.1)
    await connected_api._move_lock.acquire()  # held for good - never released

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )

    assert await asyncio.wait_for(task, timeout=1) is False
    # Gave up waiting for the lock itself - no write was ever attempted.
    assert written(connected_api) == []
    assert connected_api.busy_latched is True

    connected_api._move_lock.release()


async def test_control_blind_with_retry_rechecks_cancellation_right_before_the_write(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (K1, found in review): cancellation must be re-checked
    immediately before the write, not only once at the top of this
    method's own retry loop.

    cancel_pending_move() can land for a call that is still only
    *waiting* for the lock - after that call's own loop-top cancellation
    check (the one right at the start of `while True`) has already
    passed. A real stop winning the lock race ahead of it, running, and
    releasing leaves nobody left waiting by the time this call's own
    acquire() resolves, so has_priority_waiter() does not step it back
    either - without a second cancellation check right before the write,
    this now-cancelled move would still reach the stick immediately after
    the very stop it was supposed to yield to. Reproduced here directly
    via cancel_pending_move() and a manual lock release, standing in for
    that stop's own control_blind_stop() call, rather than driving an
    actual competing control_blind_stop() through the lock - the bug is
    in this method's own re-check (or lack of it), not in how the lock
    itself is won.

    Raises MoveCancelled rather than returning False - see that
    exception's own docstring (found in review, N1/N3/N7) for why a
    cancellation must not be collapsed into a genuine-failure return.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    # Held here to stand in for another blind's own move/stop still
    # occupying the lock - B's own acquire() below must genuinely queue
    # instead of succeeding immediately, the same as it would while a
    # stop was winning the lock race ahead of it.
    await connected_api._move_lock.acquire()

    task_b = asyncio.ensure_future(
        connected_api.control_blind_with_retry("20", CMD_UP, device_id="BBBBBB")
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task_b.done()
    assert written(connected_api) == []

    # Registers this exact call's own cancellation - exactly what
    # control_blind_stop()'s own cancel_pending_move() does - while B is
    # still only queued for the lock, after B's own loop-top check
    # (which ran before this) already passed.
    connected_api.cancel_pending_move("BBBBBB", "20")

    # The lock becomes free, as it would the instant that same stop's own
    # control_blind_stop() call released it, with nobody else queued
    # ahead of B - so has_priority_waiter() sees no one left waiting.
    connected_api._move_lock.release()

    with pytest.raises(api_module.MoveCancelled):
        await asyncio.wait_for(task_b, timeout=1)
    assert written(connected_api) == []


async def test_control_blind_with_retry_treats_a_silent_ack_timeout_like_busy(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither "t1" nor "tE" arriving at all must still retry, not hang.

    MOVE_ACK_TIMEOUT is patched down to (near) instant: asyncio.wait_for's
    own timeout path needs real elapsed time (it schedules its callback via
    loop.call_later, independent of asyncio.sleep), so patching
    asyncio.sleep alone - as the other retry tests above do - would not be
    enough on its own to make this one fast.

    Resend disabled: this test is about the ack-timeout retry, not the
    resend mechanism - leaving it enabled would spawn its own detached
    background task (see _send_move_resends_and_cleanup()) on the one
    eventual accept below, with nothing here ever awaiting it.
    """
    monkeypatch.setattr(api_module, "MOVE_ACK_TIMEOUT", 0.0)
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # See test_control_blind_with_retry_retries_on_busy_with_no_attempt_limit's
        # own comment on this same pattern just above.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    # No reply fed at all - let the zeroed-out ack-wait time out and retry
    # on its own, repeatedly, with nothing else driving it.
    await _run_until(lambda: len(written(connected_api)) >= 3, max_iterations=500)
    assert not task.done()

    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task, timeout=1) is True


async def test_control_blind_with_retry_returns_false_when_the_write_itself_fails(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A control_blind() write that fails outright (e.g. disconnected) must
    end the loop immediately - there is nothing to wait for an ack on.
    """
    connected_api._is_connected = False

    assert (
        await connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
        is False
    )
    assert written(connected_api) == []


async def test_control_blind_with_retry_serializes_two_blinds_instead_of_racing(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The actual bug fix: two blinds commanded together must queue, not race.

    If each call independently awaited wait_for_transmitter_idle() and
    then wrote, every blind waiting on the shared _transmitter_idle
    event would wake in the same instant and could write within the
    same narrow window, of which the stick accepts only one and answers
    "tE" to the rest. control_blind_with_retry() closes this by holding
    _move_lock across the *entire* write-then-retry-until-accepted
    cycle, not just the write: blind B's call below must not reach the
    wire at all until blind A's first attempt has learned its outcome
    ("t1"), not merely until A has finished writing.

    MOVE_COMMAND_EXTRA_RESENDS disabled: this test is about lock ordering
    between two different calls, not about the resend mechanism, which
    fires its own extra write on a real, unpatched delay (see its own
    comment in const.py) and would otherwise land unpredictably among the
    exact write counts/payloads this test pins down below - either stalling
    the test's own zero-delay event-loop pumping (the resend's real sleep
    never resolves within it) or racing B's own write for the same slot.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    task_a = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # A has written and is now awaiting its ack.

    task_b = asyncio.ensure_future(
        connected_api.control_blind_with_retry("20", CMD_DOWN, device_id="BBBBBB")
    )
    # Give B plenty of chances to (wrongly) proceed - it cannot, no matter
    # how many event-loop iterations pass, since _move_lock.acquire() only
    # resolves once A actually releases it, which A has not done yet.
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_a.done()
    assert not task_b.done()
    assert len(written(connected_api)) == 1

    connected_api._handle_message("t1")  # A's write is accepted
    assert await asyncio.wait_for(task_a, timeout=1) is True

    # A's own call is done, but the *transmitter* only goes idle again on
    # "t0" (transmission finished), not "t1" (transmission started) - see
    # _handle_message()'s own comment on _transmitter_idle. B is still
    # parked inside its own _wait_for_transmitter_idle() call at this
    # point, exactly where A itself was when this test began, so it needs
    # that "t0" before it can reach control_blind() at all - without it,
    # B's wait blocks on a real TRANSMIT_IDLE_TIMEOUT that no amount of
    # event-loop pumping (as opposed to actual elapsed time) ever resolves.
    connected_api._handle_message("t0")

    # B's now-unblocked call acquires the lock and writes.
    await _run_until(lambda: len(written(connected_api)) == 2)

    connected_api._handle_message("t1")  # B's write is accepted
    assert await asyncio.wait_for(task_b, timeout=1) is True


async def test_control_blind_with_retry_wakes_promptly_on_connection_lost(
    connected_api: SchellenbergUsbApi,
) -> None:
    """handle_connection_lost() must wake a parked retry loop immediately.

    Companion, end-to-end version of
    test_handle_connection_lost_also_unblocks_a_waiting_move_retry above:
    this runs control_blind_with_retry() as a real task so the wake-up
    actually has to carry it through control_blind()'s own now-disconnected
    rejection and back out, not just flip the flags handle_connection_lost()
    touches directly.
    """
    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await asyncio.sleep(0)
    assert len(written(connected_api)) == 1

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )

    assert await asyncio.wait_for(task, timeout=1) is False
    # Nothing left to check via written() here - handle_connection_lost()
    # sets _transport to None, and written() deliberately reports [] once
    # that happens (see its own docstring) rather than reflecting whether
    # a retry write was attempted. The real proof that no further retry
    # got through is `task` resolving to False above: control_blind()
    # rejects on the disconnected-state check at the top of its own next
    # loop iteration, not by timing out.
    connected_api._cancel_scheduled_reconnect()


async def test_handle_connection_lost_cancels_a_still_sleeping_resend_task(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resend task already started - Home Assistant's own eager task
    scheduling (see _retry_command_after_delay's own comment in api.py) -
    but still sleeping before its *first* resend when the connection is
    lost - must still see itself as cancelled once it wakes from that
    sleep, rather than read a blindly-wiped _move_cancel_requested as
    "not cancelled" and send that resend anyway.

    Companion to test_control_blind_with_retry_wakes_promptly_on_connection_
    lost above, for the detached resend task rather than a call still
    waiting on _move_ack_event, and end-to-end (a real resend task whose
    own cancellation check actually runs) for
    test_handle_connection_lost_also_unblocks_a_waiting_move_retry's own
    hand-set-up version of this same snapshot.

    control_blind_with_retry() is awaited directly below - a plain
    coroutine, never wrapped in its own asyncio.ensure_future() Task - so
    this test resumes in the exact same tick that call itself returns in,
    before the eagerly-started resend task gets a turn to resume past its
    own first asyncio.sleep() and actually send that first resend.
    Wrapping it in a separate Task instead would add exactly that extra
    event-loop hop, letting the resend task's first resend slip out
    before anything awaiting that Task could observe it as done. See
    test_control_blind_with_retry_still_cancellable_after_its_own_
    return's own docstring for the same fix applied there too.

    written() cannot tell a resend correctly suppressed by this check
    apart from one control_blind() itself merely refused once
    disconnected (see its own docstring) - both leave the transport
    untouched once handle_connection_lost() has already set it to None
    (see written()'s own docstring). Wrapping control_blind() instead
    proves the narrower claim this test is actually about: the resend
    loop's own cancellation check took its `break` before its first
    resend, so control_blind() is never called a second time at all,
    rather than being called and only then declining to transmit.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    control_blind_spy = AsyncMock(wraps=connected_api.control_blind)
    monkeypatch.setattr(connected_api, "control_blind", control_blind_spy)

    async def deliver_ack_once_written() -> None:
        await _run_until(lambda: len(written(connected_api)) == 1)
        connected_api._handle_message("t1")  # the primary move write is accepted

    ack_deliverer = asyncio.ensure_future(deliver_ack_once_written())

    assert (
        await connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
        is True
    )
    await ack_deliverer
    # Genuinely still just the primary write - see this test's own
    # docstring for why awaiting the call directly, rather than a
    # separate Task standing in for it, resumes before the resend task
    # gets a turn to send even its first resend.
    assert control_blind_spy.call_count == 1
    # The detached resend task has not yet reached its own first
    # cancellation check either - this test coroutine has not itself
    # yielded since the line above, and instant_sleep needs one real
    # event-loop tick to resolve.
    assert len(connected_api._moves_in_progress.get(("ABCDEF", "10"), ())) == 1

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )

    # Snapshotted into _move_cancel_requested, not wiped alongside
    # _moves_in_progress - see handle_connection_lost()'s own comment.
    assert connected_api._moves_in_progress == {}
    assert len(connected_api._move_cancel_requested.get(("ABCDEF", "10"), ())) == 1

    # Let the resend task's own first sleep resolve and its loop
    # actually check for the first time.
    await connected_api.hass.async_block_till_done()

    # Still exactly one call, never two - the resend loop saw its own
    # token already cancelled on its very first check and broke out
    # before calling control_blind() at all.
    assert control_blind_spy.call_count == 1
    assert connected_api._moves_in_progress == {}
    assert connected_api._move_cancel_requested == {}
    connected_api._cancel_scheduled_reconnect()


async def test_control_blind_stop_serializes_two_stops_instead_of_racing(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop-vs-stop collision fix: two blinds stopped together must queue.

    Mirrors test_control_blind_with_retry_serializes_two_blinds_instead_of_
    racing above, but for two concurrent control_blind_stop() calls: both
    used to go through the plain, lock-free control_blind() and could write
    within the same instant, one of them answered "tE" and silently lost
    since control_blind() itself never waits for or retries that reply.
    control_blind_stop() closes this by sharing _move_lock (see its own
    docstring), so blind B's write must not reach the wire at all until
    blind A's first attempt has learned its outcome.

    STOP_COMMAND_EXTRA_RESENDS disabled - see the mirrored move-side test's
    own comment on why: this test pins down lock ordering, not the resend.
    """
    monkeypatch.setattr(api_module, "STOP_COMMAND_EXTRA_RESENDS", 0)
    task_a = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # A has written and is now awaiting its ack.

    task_b = asyncio.ensure_future(
        connected_api.control_blind_stop("20", device_id="BBBBBB")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_a.done()
    assert not task_b.done()
    assert len(written(connected_api)) == 1

    connected_api._handle_message("t1")  # A's stop is accepted
    assert await asyncio.wait_for(task_a, timeout=1) is StopOutcome.CONFIRMED

    # Same reasoning as the move-vs-move test: B is parked waiting for the
    # transmitter to actually go idle ("t0"), not merely for A's own task
    # to finish ("t1").
    connected_api._handle_message("t0")

    await _run_until(lambda: len(written(connected_api)) == 2)

    connected_api._handle_message("t1")  # B's stop is accepted
    assert await asyncio.wait_for(task_b, timeout=1) is StopOutcome.CONFIRMED


async def test_control_blind_stop_waits_for_its_own_blinds_in_flight_transmission(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop must not collide with its own move's in-flight write.

    If a blind's own close command's first write is still transmitting
    (no "t0" yet) when its stop arrives right after, cancel_pending_move()
    only ends a *retry* that has not happened yet - it cannot un-send a
    write already on the wire. The fix is control_blind_stop() itself
    waiting for the transmitter to clear before writing, exactly like a
    move already does.

    asyncio.sleep is patched to instant rather than disabling
    STOP_COMMAND_EXTRA_RESENDS outright: unlike the two *other*,
    lock-ordering sibling tests in this file, which disable the count
    because a real resend there would land an unplanned extra write
    mid-sequence and corrupt their own precise write-count/payload
    assertions between two competing calls, this test makes no assertion
    at all after its own single stop is accepted - so there is nothing
    for the real, production STOP_COMMAND_EXTRA_RESENDS resend loop to
    corrupt by actually running here, only its real-time delay worth
    avoiding.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # A bare `return None` never actually yields to the event loop -
        # see test_control_blind_stop_sends_two_extra_resends_after_being_
        # accepted's own comment on this exact pitfall, which applies
        # here identically: this task runs as a genuinely separate
        # asyncio.Task, and the pumping loop below yields through this
        # same patched asyncio.sleep.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    # Simulate this blind's own close write still being in flight: nothing
    # needs to be awaiting ack for a bare "t1" to clear _transmitter_idle.
    connected_api._handle_message("t1")

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="ABCDEF")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []

    # The in-flight transmission finally finishes.
    connected_api._handle_message("t0")

    await _run_until(lambda: len(written(connected_api)) == 1)
    connected_api._handle_message("t1")  # the stop itself is accepted
    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED


async def test_control_blind_stop_sends_two_extra_resends_after_being_accepted(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STOP_COMMAND_EXTRA_RESENDS: two extra best-effort stop frames.

    This protocol gives no end-to-end delivery confirmation for any
    transmit, stop included (motor_result stays unknown either way; see
    this constant's own comment in const.py), so a single stop frame
    lost to interference leaves the motor with nothing telling it to
    stop. control_blind_stop() fires two extra, best-effort
    control_blind() writes - unlocked, no ack-wait of their own, exactly
    like the give-up fallback already at the bottom of this same method
    - after its own primary, acked stop is accepted, rather than relying
    on that single frame alone. See this constant's own comment in
    const.py for why two is still safe.

    These now run inside a detached background task
    (_send_stop_resends_and_cleanup()) rather than inline before this
    same call returns - see control_blind_stop()'s own docstring for why
    - so this test waits for that task via hass.async_block_till_done()
    before checking the final write count, rather than assuming the task
    resolving CONFIRMED already means they have fired.
    """

    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # A bare `return None` never actually yields to the event loop
        # (see test_control_blind_with_retry_retries_on_busy_with_no_
        # attempt_limit's own comment on this exact pitfall), which is
        # fatal here specifically: control_blind_stop() below runs as a
        # genuinely separate asyncio.Task (via ensure_future), and
        # _run_until()'s own polling loop yields through this same
        # patched asyncio.sleep - with a bare `return None`, neither that
        # loop nor the task it is waiting on ever actually gets a turn,
        # so _run_until() would spin for its full 100 iterations and
        # raise, never reaching this test's real assertions at all.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary stop is accepted

    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED
    await connected_api.hass.async_block_till_done()
    # The primary stop plus two extra, best-effort resends - all three
    # plain stop writes for the same device, since control_blind() itself
    # never waits for or reacts to a reply (see its own docstring).
    assert len(written(connected_api)) == 3


async def test_control_blind_stop_honors_a_per_call_stop_resends_override(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_resends overrides STOP_COMMAND_EXTRA_RESENDS for this one call -
    cover.py's own per-blind CONF_STOP_RESENDS override (config_flow.py's
    edit step), threaded through to _send_stop_resends_and_cleanup(). The
    global constant is deliberately left at its real value (2) here; 0 is
    also a deliberate, valid per-blind choice (resends off for this blind -
    see config_flow.py's own invalid_resend_count validation), so this
    doubles as coverage that 0 genuinely suppresses every resend, not just
    some.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA", stop_resends=0)
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary stop is accepted

    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED
    await connected_api.hass.async_block_till_done()
    # Just the primary stop - the override of 0 must suppress both of
    # STOP_COMMAND_EXTRA_RESENDS' own resends entirely.
    assert len(written(connected_api)) == 1


async def test_control_blind_stop_honors_a_per_call_stop_resend_delay_override(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Mirrors test_control_blind_with_retry_honors_a_per_call_move_
    resend_delay_override above, for stop_resend_delay overriding
    STOP_COMMAND_RESEND_DELAY_SECONDS and _send_stop_resends_and_
    cleanup() instead.
    """
    task = asyncio.ensure_future(
        connected_api.control_blind_stop(
            "10", device_id="AAAAAA", stop_resends=1, stop_resend_delay=0.2
        )
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    accepted_at = time.monotonic()
    connected_api._handle_message("t1")  # the primary stop is accepted

    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED
    # See the move-side mirror test's own comment above for why this is
    # async_block_till_done() rather than _run_until().
    await connected_api.hass.async_block_till_done()
    elapsed = time.monotonic() - accepted_at
    assert len(written(connected_api)) == 2
    assert 0.15 < elapsed < STOP_COMMAND_RESEND_DELAY_SECONDS


async def test_control_blind_stop_skips_resends_once_a_real_stop_frame_arrives(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed motor-stop echo makes the remaining resends unnecessary.

    Companion to test_control_blind_stop_sends_two_extra_resends_after_
    being_accepted above: those two resends exist only to cover for a
    *lost* primary stop frame; once this blind's own real "ss" STOPPED
    status frame has actually arrived, the motor is independently known
    to be stopped already, so firing them anyway would just be
    redundant RF traffic on an already-busy shared transmitter.
    register_entity() below gives this device_id a status identity to
    receive that frame on - a plain device_id with none registered is
    exactly the scenario the test above exercises, which still passes
    unchanged (asserts all three writes), so this is additive, not a
    replacement.

    Also waits for the detached resend task via hass.async_block_till_
    done() before the final assertion - see the companion test above's
    own docstring for why.
    """
    connected_api.register_entity("AAAAAA", "10", "Test Blind")
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # See the matching comment on the companion test above for why a
        # bare `return None` would never let this task actually run.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary stop is accepted
    # The motor's own real echo, independent of and after that stick
    # accept - see _stop_confirmed_at's own comment in api.py.
    connected_api._handle_message("ss" + "10" + "AAAAAA" + CMD_STOP + "00000000")

    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED
    # Neither best-effort resend fired - just the one, already-confirmed
    # primary write.
    assert len(written(connected_api)) == 1


async def test_control_blind_stop_acked_at_out_records_time_before_resends(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acked_at_out exists so async_stop_cover() (cover.py) can correct its
    own final position estimate for whatever gap remains between the
    primary accept and this call actually resuming - see that parameter's
    own paragraph in this method's docstring for the full reasoning. Must
    report the moment of the primary accept itself.

    This call's own two extra resends run in a detached background task
    now (_send_stop_resends_and_cleanup()) rather than inline, so they can
    no longer push this value later by actually delaying this call's own
    return the way an earlier version of this method could - a future
    regression moving the append below back to after spawning that task
    would still be caught here all the same, since accept_time is
    captured independently, before "t1" is even delivered.

    A fake, controllable clock - rather than plain real time.monotonic() -
    still makes asyncio.sleep's own patched advance clearly distinguishable
    from whatever time.monotonic() reports when this call actually
    resumes. Awaited through _run_until() rather than asyncio.wait_for()'s
    own real-time timeout: that timeout is itself implemented on top of
    time.monotonic(), so the same patch would otherwise starve a real
    deadline of any genuine wall-clock time to measure against.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float, *args: object, **kwargs: object) -> None:
        clock.advance(delay)
        # A bare `return` here would never let the writer task run.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    acked_at_out: list[float] = []
    task = asyncio.ensure_future(
        connected_api.control_blind_stop(
            "10", device_id="AAAAAA", acked_at_out=acked_at_out
        )
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    accept_time = clock()
    connected_api._handle_message("t1")

    await _run_until(lambda: task.done())
    assert task.result() is StopOutcome.CONFIRMED
    assert acked_at_out == [accept_time]
    await connected_api.hass.async_block_till_done()


async def test_control_blind_stop_overlapping_calls_do_not_cross_contaminate_ack_times(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard for the race this fix closes: a second
    control_blind_stop() call for the same device, landing while the
    first call is still inside its own best-effort resend phase (lock
    already released there - see this method's own docstring), must
    never have its own acked_at_out receive the other call's own accept
    time, or vice versa.

    Before the per-call acked_at_out fix this guards, both calls wrote the
    one moment their own primary write was accepted into a single,
    device-keyed dict, read back only later through a separate getter - a
    window, for the *same* device, where a second call's own accept could
    overwrite the first call's entry before the first call's own caller
    ever read it back. acked_at_out instead hands each call its own value
    directly, with no shared state left for a second, overlapping call to
    overwrite - found in review, and unaffected by control_blind_stop()'s
    own resends moving to a detached task since: each call's own accept is
    appended, synchronously, before that call ever spawns its own resend
    task, let alone before a second call's.

    control_blind_stop() itself now returns right after its own accept,
    so it is no longer *this call* that sits parked mid-resend the way it
    used to - that now happens inside its own detached background task
    (_send_stop_resends_and_cleanup()) instead, after this call has
    already returned. asyncio.sleep is patched selectively: only the very
    first call to it with the resend loop's own delay blocks, on a gate
    this test releases explicitly - every other call (including both of
    the second call's own two resends) resolves straight away. This lets
    the second call's entire lifecycle run to completion while the first
    call's own detached resend task is deterministically still parked on
    its own first resend, rather than racing against however the event
    loop happens to schedule the two tasks relative to each other.
    """
    real_sleep = asyncio.sleep
    resend_sleep_calls = 0
    first_resend_gate = asyncio.Event()

    async def controlled_sleep(delay: float, *args: object, **kwargs: object) -> None:
        nonlocal resend_sleep_calls
        if delay == STOP_COMMAND_RESEND_DELAY_SECONDS:
            resend_sleep_calls += 1
            if resend_sleep_calls == 1:
                await first_resend_gate.wait()
                return
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", controlled_sleep)

    acked_a: list[float] = []
    acked_b: list[float] = []

    task_a = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA", acked_at_out=acked_a)
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task_a, timeout=1) is StopOutcome.CONFIRMED
    assert len(acked_a) == 1
    # task_a itself has already returned - its own best-effort resends now
    # run inside a detached task instead, parked on first_resend_gate.
    await _run_until(lambda: resend_sleep_calls == 1)

    connected_api._handle_message("t0")
    task_b = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA", acked_at_out=acked_b)
    )
    await _run_until(
        lambda: written(connected_api).count(_blind_payload("10", CMD_STOP)) == 2
    )
    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task_b, timeout=1) is StopOutcome.CONFIRMED

    assert len(acked_a) == 1
    assert len(acked_b) == 1
    assert acked_a[0] != acked_b[0]

    first_resend_gate.set()
    await connected_api.hass.async_block_till_done()


async def test_control_blind_stop_skips_its_own_resend_once_cancelled(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new move or stop for this device must end a prior stop's own
    still-pending detached resend task, not let it fire anyway and
    silently re-stop (or interfere with) a device a newer command has
    already moved on from - after that task has already sent a resend
    of its own, not only when cancellation happens to land before its
    very first one. A version of this test that gated the first resend
    delay and cancelled before ever releasing it (so no resend was ever
    actually sent) would still pass even if cancel_pending_move() were a
    no-op that checked nothing at all, since the loop would never reach
    its own resend-send call either way - proving only that the first
    delay was gated, not that cancellation itself does anything.

    Mirrors test_control_blind_with_retry_skips_the_resend_once_a_stop_is_
    requested for this exact same mechanism on the stop side instead, but
    cannot reuse its instant-sleep-then-cancel-before-awaiting structure
    unchanged: with asyncio.sleep patched to resolve instantly throughout,
    the detached task's entire first loop iteration (its own delay, both
    checks, and the resend write itself) would run to completion before
    this test coroutine ever regained control from awaiting task, the
    same race test_control_blind_stop_overlapping_calls_do_not_cross_
    contaminate_ack_times's own docstring already describes from scratch,
    the one time this test gated the first delay instead of the second.
    Gating only the *second* resend's own delay behind an Event, and
    leaving the first to resolve instantly as before, lets the first
    resend fire for real - proving this test rig genuinely exercises that
    call site - while still deterministically parking the detached task
    right before its second one, so cancel_pending_move() can be called
    exactly there rather than racing however the event loop happens to
    schedule the two relative to each other.

    This covers cancellation landing once the stop has already been
    accepted and its resend task is already running; test_control_blind_
    stop_registers_its_token_before_its_own_write_a2 below covers the
    earlier case the A2 fix exists for - cancellation landing before this
    call's own primary write has even gone out.
    """
    real_sleep = asyncio.sleep
    resend_sleep_calls = 0
    second_resend_gate = asyncio.Event()

    async def controlled_sleep(delay: float, *args: object, **kwargs: object) -> None:
        nonlocal resend_sleep_calls
        if delay == STOP_COMMAND_RESEND_DELAY_SECONDS:
            resend_sleep_calls += 1
            if resend_sleep_calls == 2:
                await second_resend_gate.wait()
                return
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", controlled_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary stop is accepted
    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED
    # task itself has already returned - its own best-effort resends now
    # run inside the detached task instead. Its first delay resolves
    # instantly and its resend actually goes out here, deterministically
    # parked on second_resend_gate immediately afterwards rather than
    # merely assumed to reach that point.
    await _run_until(lambda: resend_sleep_calls == 2)
    assert len(written(connected_api)) == 2

    connected_api.cancel_pending_move("AAAAAA", "10")
    second_resend_gate.set()

    await connected_api.hass.async_block_till_done()
    # The primary write plus the one resend already sent before
    # cancellation - the second resend's own cancellation check skipped
    # it, not merely delayed it.
    assert len(written(connected_api)) == 2
    assert connected_api._moves_in_progress == {}
    assert connected_api._move_cancel_requested == {}


async def test_control_blind_stop_registers_its_token_before_its_own_write_a2(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression (A2, found in review): control_blind_stop() must
    register its own move_call_token in _moves_in_progress up front,
    before its own primary write is even attempted - not only once that
    write is confirmed accepted.

    Previously, a new move command for this same identity, issued while
    this stop was still only waiting for the lock or for the stick to go
    idle, called cancel_pending_move() too early to find any token at
    all - since none existed yet - so that cancellation request was
    silently lost: once this stop's own later, detached resends then
    fired on schedule, they could still land after, and re-stop, the new
    move that had by then genuinely started. Holds _move_lock externally
    to force control_blind_stop() to genuinely queue for it, so the
    token's existence can be asserted before the primary write ever
    happens - the one thing the pre-fix code could not do - and confirms
    a cancel_pending_move() call made at that point is not lost: the
    primary write itself still goes through and is still CONFIRMED (this
    can never cancel the primary write, only the detached resends - see
    this method's own docstring), but the resend that would otherwise
    follow is skipped entirely.
    """
    await connected_api._move_lock.acquire()

    task = asyncio.ensure_future(
        connected_api.control_blind_stop(
            "10", device_id="AAAAAA", stop_resends=1, stop_resend_delay=0
        )
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []
    # The core of this fix: the token already exists, before the write.
    assert len(connected_api._moves_in_progress.get(("AAAAAA", "10"), ())) == 1

    connected_api.cancel_pending_move("AAAAAA", "10")
    connected_api._move_lock.release()

    await _run_until(lambda: len(written(connected_api)) == 1)
    connected_api._handle_message("t1")  # the primary stop is still accepted
    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED

    await connected_api.hass.async_block_till_done()
    # The resend never fired - cancellation, registered before the write,
    # was found by the detached resend task's very first check.
    assert len(written(connected_api)) == 1
    assert connected_api._moves_in_progress == {}


async def test_control_blind_stop_releases_its_token_when_its_own_task_is_cancelled(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression (found in a later review round): the owning task being
    cancelled - e.g. an integration unload/reload while a stop is still
    in flight - must not leak this call's own move_call_token forever.

    control_blind_stop() registers its token up front, before its own
    primary write (A2, see the sibling test above), but used to release
    it only from two explicit, enumerated exit points (FAILED, and the
    budget-exhausted fall-through) - any interruption that unwound the
    method any other way, such as asyncio.CancelledError landing while
    awaiting the ack event here, skipped both and left the token sitting
    in _moves_in_progress forever, with no later call ever able to clean
    it up. The whole method body is now wrapped in a single try/finally
    (mirroring control_blind_with_retry()'s own identical
    resend_task_spawned pattern) that releases the token on any exit
    that did not hand it off to the detached resend task.
    """
    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # Still awaiting the ack event here - the one place the pre-fix code
    # had no cleanup for at all.
    assert len(connected_api._moves_in_progress.get(("AAAAAA", "10"), ())) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert connected_api._moves_in_progress == {}
    # The inner try/finally releasing _move_lock is untouched by this fix
    # and already worked before it - asserted here too, so a regression
    # in the lock's own release isn't mistaken for this fix working.
    assert connected_api._move_lock.locked() is False


async def test_control_blind_stop_logs_the_transmitter_wait_before_writing(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The new log line must report a real, measured wait, not a fixed
    ~0s regardless of what actually happened.

    Time spent queued behind other blinds' own transmissions before this
    call's primary write goes out at all can account for a stop landing
    later than the dashboard-reported position suggests, and previously
    had no log line of its own to show it directly.

    Resend disabled - irrelevant to this log line, which fires once,
    before the primary write, and disabling it keeps this test from
    paying STOP_COMMAND_RESEND_DELAY_SECONDS' own real delay for
    nothing.
    """
    monkeypatch.setattr(api_module, "STOP_COMMAND_EXTRA_RESENDS", 0)
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.api")

    connected_api._handle_message("t1")  # wire busy with another transmission

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []

    await asyncio.sleep(0.05)  # a real, measurable wait on the busy wire

    connected_api._handle_message("t0")  # wire clears
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("t1")  # the primary stop is accepted
    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED

    wait_records = [
        record
        for record in caplog.records
        if "Stop command transmitting after waiting" in record.message
    ]
    assert len(wait_records) == 1
    assert wait_records[0].levelno == logging.INFO
    assert "device_id=AAAAAA" in wait_records[0].message
    logged_wait = float(wait_records[0].message.split("waiting ")[1].split("s for")[0])
    assert logged_wait >= 0.04


async def test_control_blind_stop_logs_exactly_once_despite_a_busy_bounce(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Mirrors test_control_blind_with_retry_logs_exactly_once_despite_a_
    busy_bounce above, for this method's own identical fix: a "tE" bounce
    before eventual acceptance must produce exactly one log line, not one
    per attempt.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(api_module, "STOP_COMMAND_EXTRA_RESENDS", 0)
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.api")

    task = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    connected_api._handle_message("tE")  # first attempt bounced busy
    await _run_until(lambda: len(written(connected_api)) == 2)  # retried

    connected_api._handle_message("t1")  # second attempt accepted
    assert await asyncio.wait_for(task, timeout=1) is StopOutcome.CONFIRMED

    wait_records = [
        record
        for record in caplog.records
        if "Stop command transmitting after waiting" in record.message
    ]
    assert len(wait_records) == 1
    assert "device_id=AAAAAA" in wait_records[0].message


async def test_control_blind_stop_falls_back_to_a_plain_write_when_the_lock_is_busy(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop must never queue for long behind a move's own retry budget.

    STOP_RETRY_BUDGET is patched down to a near-instant value so this does
    not need a real multi-second wait: _move_lock.acquire() wrapped in
    asyncio.wait_for() needs genuinely elapsed time to time out (same
    caveat as test_control_blind_with_retry_treats_a_silent_ack_timeout_
    like_busy's own docstring - patching asyncio.sleep alone would not be
    enough), unlike the monotonic-deadline checks a fake clock can jump.
    """
    monkeypatch.setattr(api_module, "STOP_RETRY_BUDGET", 0.05)
    await connected_api._move_lock.acquire()
    try:
        assert (
            await asyncio.wait_for(
                connected_api.control_blind_stop("10", device_id="ABCDEF"),
                timeout=1,
            )
            is StopOutcome.UNCONFIRMED
        )
        # Exactly the old, plain, unlocked, unretried control_blind() write -
        # never worse than before control_blind_stop() existed, just now
        # honestly reported as UNCONFIRMED rather than indistinguishable
        # from a genuinely stick-accepted stop.
        assert len(written(connected_api)) == 1
    finally:
        connected_api._move_lock.release()


def test_stop_retry_budget_covers_several_near_simultaneous_stops_n6() -> None:
    """Regression (N6, found in review): STOP_RETRY_BUDGET must stay at
    8.0s, not the old 2.0s, which covered only about one contended stop.

    A 3rd+ near-simultaneous stop (e.g. all shutters stopped together -
    the real 6-shutter deployment this was found against) exhausts a
    2.0s budget, since each is served one at a time by the shared
    stick/lock and needs its own ~1.1-1.2s transmit cycle (see this
    constant's own comment in api.py) - test_control_blind_stop_falls_
    back_to_a_plain_write_when_the_lock_is_busy above already proves what
    happens once the budget runs out: a fall back to the plain, unlocked,
    unretried write, which can then silently collide with another
    blind's own transmission and be dropped as "tE" with no further
    retry, while the dashboard still shows the blind as stopped. 8.0s
    instead covers up to six near-simultaneous stops with margin. A
    behavioral test would need several real seconds of genuine lock
    contention to exercise this directly (see that same sibling test's
    own docstring on why a fake clock cannot substitute for real elapsed
    time here) - this pins the one number that actually encodes the fix
    instead, so an accidental revert is still caught.
    """
    assert api_module.STOP_RETRY_BUDGET == 8.0


async def test_control_blind_stop_reports_failed_when_even_the_fallback_write_fails(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StopOutcome.FAILED, not UNCONFIRMED, when the fallback write itself never lands.

    Sibling to test_control_blind_stop_falls_back_to_a_plain_write_when_the_
    lock_is_busy above: that test's fallback write still reaches the wire
    fine (UNCONFIRMED - sent, just never provably accepted). Here the
    connection itself is down by the time STOP_RETRY_BUDGET gives up, so
    even that last, unlocked, unretried control_blind() write cannot reach
    the wire at all - exactly the old bare-False case (see
    test_control_blind_is_blocked_while_disconnected), which must stay
    FAILED, not get folded into the same UNCONFIRMED outcome a write that
    actually went out gets.
    """
    monkeypatch.setattr(api_module, "STOP_RETRY_BUDGET", 0.05)
    await connected_api._move_lock.acquire()
    try:
        connected_api._is_connected = False
        assert (
            await asyncio.wait_for(
                connected_api.control_blind_stop("10", device_id="ABCDEF"),
                timeout=1,
            )
            is StopOutcome.FAILED
        )
        assert written(connected_api) == []
    finally:
        connected_api._move_lock.release()


async def test_control_blind_stop_bounds_the_ack_wait_to_the_remaining_budget(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard: the ack-wait must bound itself to the time
    remaining, not the full MOVE_ACK_TIMEOUT regardless of budget.

    The ack-wait used to always wait the full MOVE_ACK_TIMEOUT (1.0s)
    regardless of how much of STOP_RETRY_BUDGET lock contention and the
    idle-wait had already spent, letting this method overrun its own
    documented budget by up to that same margin. Here, waiting for the
    transmitter to go idle is made to (realistically) eat most of a
    shrunk budget; with no ack ever arriving, the whole call must still
    finish close to STOP_RETRY_BUDGET, not budget-plus-the-full-1.0s.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.schellenberg_usb.api")
    monkeypatch.setattr(api_module, "STOP_RETRY_BUDGET", 0.3)

    async def slow_idle_wait(*_args: object, **_kwargs: object) -> bool:
        await asyncio.sleep(0.2)
        return True

    monkeypatch.setattr(connected_api, "_wait_for_transmitter_idle", slow_idle_wait)

    start = time.monotonic()
    result = await asyncio.wait_for(
        connected_api.control_blind_stop("10", device_id="ABCDEF"), timeout=2
    )
    elapsed = time.monotonic() - start

    # The write itself still goes out and is never acked - same fallback
    # behavior as before this fix, see control_blind_stop()'s own
    # docstring - so this still returns UNCONFIRMED, never CONFIRMED (the
    # fallback write landing is never proof the stick saw it).
    assert result is StopOutcome.UNCONFIRMED
    # Before this fix: ~0.2s idle wait + an unconditional, unbounded 1.0s
    # ack wait + the loop's own 0.1s backoff sleep = ~1.3s, well past the
    # 0.3s budget. Generous margin for CI jitter, still nowhere near that.
    assert elapsed < 0.6
    assert not any("within 1.0s" in record.message for record in caplog.records)


def _blind_payload(enum: str, action: str) -> bytes:
    """Build the exact bytes control_blind() writes for one command.

    Mirrors control_blind()'s own `raw_payload` f-string so tests can
    assert which of two concurrently-queued commands actually reached the
    wire first, without depending on the particular command_id/source
    values logged around the write.
    """
    return f"{CMD_TRANSMIT}{enum}9{action}0000\r\n".encode("ascii")


async def test_control_blind_stop_goes_before_an_unrelated_blinds_queued_move(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop must not wait out another blind's own already-queued move.

    Holding _move_lock across the whole wait-for-idle-then-write cycle
    would let whichever call acquired the lock first - even if it then
    had nothing to do but wait out the wire - block every later caller,
    a stop included, for that entire transmit cycle. Priority (see
    _PriorityLock) fixes this: once the wire actually clears, a waiting
    stop goes before a waiting move, regardless of which one asked for
    the lock earlier.

    Both resend counts disabled - this test pins down the exact payload of
    each of the two writes below (the stop's, then B's move), which either
    resend would otherwise land an unplanned extra write among, on a real
    delay this test's zero-delay pumping below cannot resolve.
    """
    monkeypatch.setattr(api_module, "STOP_COMMAND_EXTRA_RESENDS", 0)
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    # Some other transmission is already in flight.
    connected_api._handle_message("t1")

    # Blind B's own close is queued behind the busy wire - an ordinary waiter.
    task_b = asyncio.ensure_future(
        connected_api.control_blind_with_retry("20", CMD_DOWN, device_id="BBBBBB")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_b.done()
    assert written(connected_api) == []

    # Blind A's stop now also arrives, queued behind the same busy wire.
    task_stop = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_stop.done()
    assert written(connected_api) == []

    # The wire clears - both are waiting on the same idle event, but the
    # stop, not B's move, must be the one that actually gets to write next.
    connected_api._handle_message("t0")

    await _run_until(lambda: len(written(connected_api)) == 1)
    assert written(connected_api)[-1] == _blind_payload("10", CMD_STOP)
    assert not task_b.done()

    connected_api._handle_message("t1")  # the stop is accepted
    assert await asyncio.wait_for(task_stop, timeout=1) is StopOutcome.CONFIRMED

    # Only now, once the stop's own transmission has also finished, does
    # B's move get its turn.
    connected_api._handle_message("t0")
    await _run_until(lambda: len(written(connected_api)) == 2)
    assert written(connected_api)[-1] == _blind_payload("20", CMD_DOWN)
    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task_b, timeout=1) is True


# ---------------------------------------------------------------------------
# move_lock_busy: the public, read-only reflection of _move_lock's own
# locked() used by cover.py's contention-aware stop-lead compensation (see
# that property's own comment for why it exists).
# ---------------------------------------------------------------------------


async def test_move_lock_busy_reflects_the_shared_locks_own_state(
    connected_api: SchellenbergUsbApi,
) -> None:
    assert connected_api.move_lock_busy is False

    await connected_api._move_lock.acquire()
    assert connected_api.move_lock_busy is True

    connected_api._move_lock.release()
    assert connected_api.move_lock_busy is False


# ---------------------------------------------------------------------------
# control_blind_exclusive(): the lock-aware wrapper around control_blind()
# for callers outside the regular cover-entity move/stop path (motor-
# direction tests, developer-tools tests, the post-teach test, the
# test_command service) that still need to share the hub-wide move-ack slot
# safely.
# ---------------------------------------------------------------------------


async def test_control_blind_exclusive_sends_and_returns_true_on_accept(
    connected_api: SchellenbergUsbApi,
) -> None:
    task = asyncio.ensure_future(
        connected_api.control_blind_exclusive("10", CMD_STOP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    assert written(connected_api) == [_blind_payload("10", CMD_STOP)]

    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task, timeout=1) is True
    assert connected_api._move_awaiting_ack is False
    assert connected_api._move_lock.locked() is False


async def test_control_blind_exclusive_returns_false_when_the_write_itself_fails(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A control_blind() write that fails outright (e.g. disconnected) must
    end this immediately, same as control_blind_with_retry() - there is
    nothing to wait for an ack on, and the lock must still be released.
    """
    connected_api._is_connected = False

    assert (
        await connected_api.control_blind_exclusive("10", CMD_UP, device_id="ABCDEF")
        is False
    )
    assert written(connected_api) == []
    assert connected_api._move_awaiting_ack is False
    assert connected_api._move_lock.locked() is False


async def test_control_blind_exclusive_returns_true_on_a_silent_ack_timeout(
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unlike control_blind_with_retry()/control_blind_stop(), a missing or
    "busy" reply here is neither retried nor treated as failure -
    control_blind() itself never gave any of these callers ack feedback to
    begin with (see control_blind_exclusive()'s own docstring). The wait
    only exists so that reply, whenever it does arrive, is consumed here
    rather than leaking into whichever call acquires the lock next.
    MOVE_ACK_TIMEOUT is patched down so this does not need a real 1s wait -
    same caveat as test_control_blind_with_retry_treats_a_silent_ack_
    timeout_like_busy above: asyncio.wait_for's own timeout path needs
    genuinely elapsed time, independent of asyncio.sleep.
    """
    monkeypatch.setattr(api_module, "MOVE_ACK_TIMEOUT", 0.0)
    caplog.set_level(logging.WARNING, logger="custom_components.schellenberg_usb.api")

    result = await asyncio.wait_for(
        connected_api.control_blind_exclusive("10", CMD_STOP, device_id="ABCDEF"),
        timeout=1,
    )

    assert result is True
    assert written(connected_api) == [_blind_payload("10", CMD_STOP)]
    assert connected_api._move_awaiting_ack is False
    assert connected_api._move_lock.locked() is False
    assert any(
        "No t1/tE reply to test write" in record.message for record in caplog.records
    )


async def test_control_blind_exclusive_does_not_steal_another_blinds_ack_slot(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard: control_blind_exclusive() must not let an
    unrelated blind's write steal this blind's move-ack slot.

    Before this fix, every one of control_blind_exclusive()'s current
    callers (the pairing wizard's motor-direction test, the reconfigure
    wizard's developer-tools test, the post-teach open+stop test, and the
    test_command service) called control_blind() directly - no lock at
    all - even though the wire protocol carries no correlation id and
    _handle_message() attributes any t1/t0/tE reply to whichever call
    currently has _move_awaiting_ack set. Blind A's ordinary move, mid-
    ack-wait, could have a totally unrelated test of blind B write right
    over it: B's write going out while A's slot is still marked
    outstanding means the stick's reply for B gets attributed to A
    instead - reproduced here with a real
    control_blind_with_retry() call standing in for blind A's own
    in-flight move.

    MOVE_COMMAND_EXTRA_RESENDS disabled: without it, A's own resend (fired
    on a real, unpatched delay once its "t1" below is handled) can land
    its own extra write during the same real time the `wait_for(task_a,
    ...)` below is already letting elapse, so by the time this test
    checks for B's write, the count has jumped straight past the exact
    value it polls for - B's write did happen, just not at the count this
    test would otherwise observe it at. control_blind_exclusive() (B's own
    call) has no resend of its own and is unaffected either way.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    task_a = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # A has written and is now the sole owner of the hub-wide ack slot.
    assert connected_api._move_awaiting_ack is True

    task_b = asyncio.ensure_future(
        connected_api.control_blind_exclusive("20", CMD_STOP, device_id="BBBBBB")
    )
    # However many event-loop iterations pass, B cannot steal the slot -
    # _move_lock.acquire() only resolves once A actually releases it.
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_a.done()
    assert not task_b.done()
    assert len(written(connected_api)) == 1

    connected_api._handle_message("t1")  # correctly attributed to A
    assert await asyncio.wait_for(task_a, timeout=1) is True
    # No assertion on _move_awaiting_ack here: B is already queued right
    # behind A on the same _move_lock, so the instant A's "async with"
    # releases it, B's own continuation is scheduled ahead of this test
    # coroutine's own resumption (lock.release() wakes B before task_a's
    # done-callback wakes this await) - B reliably re-claims the slot for
    # itself, True, before control returns here. That is correct exclusive-
    # lock behavior, not a steal: B still could not write, and could not
    # observe A's reply, while A actually held the slot (already proven by
    # the asserts above), and the full round-trip below proves B's own
    # write and its own reply attribution are still correct once it is
    # genuinely B's turn.

    # Only now may B's write reach the wire.
    await _run_until(lambda: len(written(connected_api)) == 2)
    assert written(connected_api)[-1] == _blind_payload("20", CMD_STOP)
    connected_api._handle_message("t1")  # correctly attributed to B
    assert await asyncio.wait_for(task_b, timeout=1) is True


async def test_control_blind_exclusive_serializes_two_calls_instead_of_racing(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Two concurrent test/service calls must also queue through the same
    lock, not just a test call against a real move/stop (see the steal-
    protection test above) - the hub-wide ack slot is exactly as unsafe to
    double-book between two of these calls as between one of them and a
    real move.
    """
    task_a = asyncio.ensure_future(
        connected_api.control_blind_exclusive("10", CMD_UP, device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    task_b = asyncio.ensure_future(
        connected_api.control_blind_exclusive("20", CMD_DOWN, device_id="BBBBBB")
    )
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_a.done()
    assert not task_b.done()
    assert len(written(connected_api)) == 1

    connected_api._handle_message("t1")  # A's write is accepted
    assert await asyncio.wait_for(task_a, timeout=1) is True

    # Unlike control_blind_with_retry()/control_blind_stop(), this does not
    # wait for the transmitter to go idle before writing - control_blind()
    # itself never did (see its own docstring) - so B's write goes out as
    # soon as it holds the lock, with no "t0" needed first.
    await _run_until(lambda: len(written(connected_api)) == 2)

    connected_api._handle_message("t1")  # B's write is accepted
    assert await asyncio.wait_for(task_b, timeout=1) is True


# ---------------------------------------------------------------------------
# _PriorityLock: the custom lock control_blind_stop() shares with
# control_blind_with_retry() via priority=True, exercised directly rather
# than only indirectly through the two methods above.
# ---------------------------------------------------------------------------


async def test_priority_lock_free_acquire_is_immediate() -> None:
    lock = api_module._PriorityLock()
    assert lock.locked() is False
    await lock.acquire()
    assert lock.locked() is True
    lock.release()
    assert lock.locked() is False


async def test_priority_lock_release_without_acquire_raises() -> None:
    lock = api_module._PriorityLock()
    with pytest.raises(RuntimeError):
        lock.release()


async def test_priority_lock_ordinary_waiters_stay_fifo() -> None:
    """Two ordinary acquires queue in arrival order, like asyncio.Lock."""
    lock = api_module._PriorityLock()
    await lock.acquire()

    order: list[str] = []

    async def waiter(name: str) -> None:
        await lock.acquire()
        order.append(name)
        lock.release()

    task_a = asyncio.ensure_future(waiter("a"))
    await asyncio.sleep(0)
    task_b = asyncio.ensure_future(waiter("b"))
    await asyncio.sleep(0)

    lock.release()  # hands off to whichever queued first
    await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=1)

    assert order == ["a", "b"]


async def test_priority_lock_priority_jumps_ordinary_waiters() -> None:
    """A priority acquire is served before an ordinary one still queued.

    The actual bug fix this exists for: control_blind_stop() must not
    wait behind an unrelated blind's own move that merely asked for the
    lock earlier.
    """
    lock = api_module._PriorityLock()
    await lock.acquire()

    order: list[str] = []

    async def ordinary_waiter() -> None:
        await lock.acquire()
        order.append("ordinary")
        lock.release()

    async def priority_waiter() -> None:
        await lock.acquire(priority=True)
        order.append("priority")
        lock.release()

    ordinary_task = asyncio.ensure_future(ordinary_waiter())
    await asyncio.sleep(0)  # ordinary waiter queues first
    priority_task = asyncio.ensure_future(priority_waiter())
    await asyncio.sleep(0)

    lock.release()
    await asyncio.wait_for(asyncio.gather(ordinary_task, priority_task), timeout=1)

    assert order == ["priority", "ordinary"]


async def test_priority_lock_priority_never_preempts_the_current_holder() -> None:
    """Priority jumps other *waiters*, never whoever already holds the lock."""
    lock = api_module._PriorityLock()
    await lock.acquire()
    assert lock.locked() is True

    priority_task = asyncio.ensure_future(lock.acquire(priority=True))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not priority_task.done()  # still held by the first acquire

    lock.release()
    await asyncio.wait_for(priority_task, timeout=1)
    assert lock.locked() is True
    lock.release()


async def test_priority_lock_has_priority_waiter() -> None:
    """has_priority_waiter() is what lets an ordinary holder step back.

    See control_blind_with_retry()'s own use of this: it is what actually
    keeps a holder that merely got to the lock first from occupying it for
    an entire transmit cycle doing nothing but wait once a higher-priority
    control_blind_stop() call is waiting its turn.
    """
    lock = api_module._PriorityLock()
    assert lock.has_priority_waiter() is False

    await lock.acquire()
    assert lock.has_priority_waiter() is False  # nothing queued yet

    priority_task = asyncio.ensure_future(lock.acquire(priority=True))
    await asyncio.sleep(0)
    assert lock.has_priority_waiter() is True

    lock.release()
    await asyncio.wait_for(priority_task, timeout=1)
    assert lock.has_priority_waiter() is False  # served, no longer queued
    lock.release()


async def test_priority_lock_two_priority_waiters_stay_fifo_among_themselves() -> None:
    lock = api_module._PriorityLock()
    await lock.acquire()

    order: list[str] = []

    async def waiter(name: str) -> None:
        await lock.acquire(priority=True)
        order.append(name)
        lock.release()

    task_a = asyncio.ensure_future(waiter("a"))
    await asyncio.sleep(0)
    task_b = asyncio.ensure_future(waiter("b"))
    await asyncio.sleep(0)

    lock.release()
    await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=1)

    assert order == ["a", "b"]


async def test_priority_lock_async_context_manager() -> None:
    """`async with lock` must itself acquire and release: `locked()` reports
    True while the block is entered and False again once it exits normally.
    """
    lock = api_module._PriorityLock()
    async with lock:
        assert lock.locked() is True
    assert lock.locked() is False


async def test_priority_lock_cancelled_waiter_does_not_strand_the_next_one() -> None:
    """A waiter cancelled before its turn must not block whoever is next.

    Exercises the queue-removal/_wake_up_first() interaction release()
    relies on (see _PriorityLock's own docstring on mirroring asyncio.
    Lock's fairness mechanics): if a cancelled waiter were not cleaned up
    correctly, the next waiter could be left waiting forever even after
    release() runs.
    """
    lock = api_module._PriorityLock()
    await lock.acquire()

    victim = asyncio.ensure_future(lock.acquire())
    await asyncio.sleep(0)
    survivor = asyncio.ensure_future(lock.acquire())
    await asyncio.sleep(0)

    victim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await victim

    lock.release()
    await asyncio.wait_for(survivor, timeout=1)
    assert lock.locked() is True
    lock.release()


async def test_cancel_pending_move_is_a_noop_without_a_move_in_progress(
    connected_api: SchellenbergUsbApi,
) -> None:
    """The common case for most stops - nothing to cancel - must not raise
    or leave a stale cancellation sitting around (see cancel_pending_move()'s
    own docstring for why that would matter for this device's next move).
    """
    connected_api.cancel_pending_move("ABCDEF", "10")

    assert connected_api._move_cancel_requested == {}


async def test_cancel_pending_move_ends_a_waiting_retry_loop_for_that_device(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop for the same blind must end its own still-retrying move.

    See cancel_pending_move()'s and async_stop_cover()'s own docstrings:
    without this, a retry already queued for blind X could resend
    open/close after a stop for X had already gone out.
    """

    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # See test_control_blind_with_retry_retries_on_busy_with_no_attempt_limit's
        # own comment on why a bare `return None` won't do here.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)

    # Both calls are plain synchronous state changes, made back to back
    # before the task gets another chance to run - by the time it next
    # looks, it sees both: the busy reply that sends it around the loop
    # again, and the cancellation waiting at the top of that next iteration.
    connected_api._handle_message("tE")  # busy - loop goes around to retry
    connected_api.cancel_pending_move("ABCDEF", "10")

    with pytest.raises(api_module.MoveCancelled):
        await asyncio.wait_for(task, timeout=1)
    # No resend after the busy reply - cancellation was picked up at the
    # next loop-iteration boundary instead.
    assert len(written(connected_api)) == 1


async def test_cancel_pending_move_does_not_affect_a_different_devices_move(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop for blind Y must never cancel blind X's own in-flight move.

    Resend disabled: this test is only about cancellation targeting the
    right device_id, not the resend mechanism - leaving it enabled would
    spawn its own detached background task (see
    _send_move_resends_and_cleanup()) on a real, unpatched
    MOVE_COMMAND_RESEND_DELAY_SECONDS with nothing here ever awaiting it.
    """
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)
    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="AAAAAA")
    )
    await asyncio.sleep(0)

    connected_api.cancel_pending_move("BBBBBB", "20")  # unrelated device_id

    connected_api._handle_message("t1")
    assert await asyncio.wait_for(task, timeout=1) is True


async def test_cancel_pending_move_is_not_clobbered_by_a_concurrent_second_move(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second blind's own call starting must never steal blind A's spot.

    control_blind_with_retry() used to
    track "which move is in progress" (and cancel_pending_move() its
    cancellation target) as a single hub-wide device_id rather than per
    device, even though driving several blinds together is this
    integration's whole point (see README's own multi-blind example).
    Blind B merely *starting* its own call - even while still queued
    behind blind A and long before B ever reaches the wire - ran its own
    first line and silently overwrote that single shared device_id with
    B's, with no regard for A's own call still genuinely in flight. A stop
    for A arriving after that found the wrong device_id there and
    cancel_pending_move() silently no-opped - exactly the collision this
    mechanism exists to prevent (see its own docstring) - so A's retry
    loop would have resent its own open/close command after A's own stop
    had already gone out.

    Unlike test_cancel_pending_move_does_not_affect_a_different_devices_move
    above, which only ever starts one call and so never actually exercises
    the overwrite, this drives two blinds' own calls concurrently - as
    test_control_blind_with_retry_serializes_two_blinds_instead_of_racing
    does - and cancels the *first* one while the *second* is also tracked.

    This goes further than calling cancel_pending_move() in isolation: A
    starts, then B starts right after while A is still tracked as
    in-flight - the actual clobbering window - and the test does not end
    until *both* have been brought to their own, different target by an
    actual control_blind_stop() call each, cancel_pending_move() first for
    both, mirroring cover.py's own async_stop_cover() sequence exactly.
    A's own first attempt is made to hit a busy reply so its retry loop -
    and with it _moves_in_progress still genuinely holding "AAAAAA" - is
    still live at the moment its cancellation lands; without that,
    cancel_pending_move("AAAAAA") would find nothing to cancel and this
    would collapse into the always-a-no-op case the test named above
    already covers, proving nothing about the overwrite at all.

    B's own resend disabled: B (unlike A) does reach ack-success below,
    which would otherwise spawn B's own detached resend task (see
    _send_move_resends_and_cleanup()) - irrelevant to what this test is
    about (the per-device bookkeeping surviving a concurrent second call)
    and a needless source of interleaved writes this test would otherwise
    have to account for.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        # See test_control_blind_with_retry_retries_on_busy_with_no_attempt_limit's
        # own comment on why a bare `return None` won't do here.
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(api_module, "MOVE_COMMAND_EXTRA_RESENDS", 0)

    task_a = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="AAAAAA")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # A has written and is now awaiting its ack, still holding _move_lock.

    task_b = asyncio.ensure_future(
        connected_api.control_blind_with_retry("20", CMD_DOWN, device_id="BBBBBB")
    )
    # B cannot reach the wire yet (A still holds _move_lock), but it has
    # already run its own first line - exactly where the old, single
    # shared device_id got clobbered to "BBBBBB", with no regard for A's
    # own still-pending call.
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task_a.done()
    assert not task_b.done()
    assert len(written(connected_api)) == 1

    # Both calls below are plain synchronous state changes, made back to
    # back before task_a gets another chance to run - see
    # test_cancel_pending_move_ends_a_waiting_retry_loop_for_that_device's
    # own comment above for why this ordering is safe.
    connected_api._handle_message("tE")  # busy - sends A's loop around again
    connected_api.cancel_pending_move("AAAAAA", "10")

    with pytest.raises(api_module.MoveCancelled):
        await asyncio.wait_for(task_a, timeout=1)
    # A's own open command was written exactly once - no resend after the
    # busy reply - no matter what B itself has done by now: "tE" never
    # touches _transmitter_idle (see _handle_message()'s own t1/t0/tE
    # comment), so B may already have raced ahead on its own account and
    # written its own, unrelated command while A was being cancelled.
    assert written(connected_api).count(_blind_payload("10", CMD_UP)) == 1

    # B's own call is unaffected by A's cancellation and still completes
    # normally - proving this isn't just A winning at B's expense instead.
    # Bringing B home works the same way regardless of which of the two
    # possible points it reached above (already written and awaiting its
    # own ack, or still parked awaiting the transmitter): "t0" only ever
    # touches _transmitter_idle, never the ack mechanism (same comment),
    # so sending it is harmless even if B already has what it needs.
    connected_api._handle_message("t0")
    await _run_until(
        lambda: written(connected_api).count(_blind_payload("20", CMD_DOWN)) == 1
    )
    connected_api._handle_message("t1")  # B's write is accepted
    assert await asyncio.wait_for(task_b, timeout=1) is True

    # A has now reached its own target and gets its own real stop, exactly
    # the way cover.py's async_stop_cover() drives one: cancel first, then
    # the stop itself. The cancel is already a no-op by now (A's retry
    # loop is long since finished) - this only proves cancel_pending_move()
    # stays harmless when called unconditionally, per its own docstring,
    # once there is genuinely nothing left for it to cancel. The last "t1"
    # above (B's own accepted write) cleared _transmitter_idle - see
    # _handle_message()'s own comment, any accepted write does that, not
    # only a move's - so the stop below needs a "t0" before it can reach
    # the wire, the same as any other call would.
    connected_api.cancel_pending_move("AAAAAA", "10")
    stop_a = asyncio.ensure_future(
        connected_api.control_blind_stop("10", device_id="AAAAAA")
    )
    connected_api._handle_message("t0")
    await _run_until(
        lambda: written(connected_api).count(_blind_payload("10", CMD_STOP)) == 1
    )
    connected_api._handle_message("t1")  # A's own stop is accepted
    assert await asyncio.wait_for(stop_a, timeout=1) is StopOutcome.CONFIRMED

    # B then reaches its own, different target and gets its own stop too -
    # unaffected by anything done for A above. The test ends only once
    # this, B's own stop, has actually been accepted as well.
    connected_api.cancel_pending_move("BBBBBB", "20")  # same unconditional no-op
    stop_b = asyncio.ensure_future(
        connected_api.control_blind_stop("20", device_id="BBBBBB")
    )
    connected_api._handle_message("t0")  # A's own stop-ack above cleared this
    await _run_until(
        lambda: written(connected_api).count(_blind_payload("20", CMD_STOP)) == 1
    )
    connected_api._handle_message("t1")  # B's own stop is accepted
    assert await asyncio.wait_for(stop_b, timeout=1) is StopOutcome.CONFIRMED


async def test_cancel_pending_move_reaches_a_still_running_call_after_a_sibling_exits(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sibling call's own exit must not erase a device_id still in use.

    An earlier fix attempt within this same release left this gap open:
    _moves_in_progress was, at that point, a plain set, so
    two genuinely concurrent control_blind_with_retry() calls for the very
    same device_id were indistinguishable from each other once either
    call's own `finally` ran - whichever one happened to exit *first*
    unconditionally discarded the device_id, even while the other call was
    still genuinely in flight. A cancel_pending_move() landing after that
    point found nothing there to cancel and silently no-opped, even though
    a real call for that exact device was still retrying or about to
    resend.

    Driving two REAL concurrent tasks for the same device_id to prove this
    would leave the moment either one "wins" the race to reach the wire
    first up to asyncio's own scheduling order - exactly the raciness
    test_cancel_pending_move_is_not_clobbered_by_a_concurrent_second_move's
    own docstring above already acknowledges and tolerates for its two-
    *different*-device case ("B may already have raced ahead..."). That
    looseness is fine there, where only the eventual outcome matters, but
    it cannot pin down this specific bug: whether the device_id survives a
    sibling's exit depends on getting the exit ordering exactly right, not
    on which call eventually finishes first.

    So instead of a second real task, this directly pre-sets
    _moves_in_progress to stand in for a second, concurrent call's own
    token for this same device_id - already under way and still in flight
    when this call exits - deterministically, with no dependence on
    scheduling order. One real call is then driven through a full
    accept-plus-resend life cycle (MOVE_COMMAND_EXTRA_RESENDS's own write
    needs no further ack - see control_blind()'s own docstring - so
    nothing beyond the one "t1" below is needed to let it run to
    completion), and the test asserts the stand-in's own token is still
    there, on its own, once this call's own cleanup has run - proving
    this call's own exit discarded only its own token rather than wiping
    out a sibling's still-live claim (or the whole entry) with it.

    That cleanup is no longer control_blind_with_retry()'s own `finally`
    for this accept-and-resend path - it is now
    _send_move_resends_and_cleanup()'s own `finally`, run once its
    detached task actually finishes (see resend_task_spawned in
    control_blind_with_retry() itself) - so this test waits for that task
    via hass.async_block_till_done() before checking the cleanup below,
    rather than assuming task resolving True already means it happened.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    # Stands in for a second, concurrent control_blind_with_retry() call's
    # own token for this exact same device_id, already under way before
    # this one starts.
    sibling_token = object()
    connected_api._moves_in_progress[("ABCDEF", "10")] = {sibling_token}

    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    # Both this call's own, freshly minted token and the stand-in sibling's
    # are now in the set - this call's own entry added to it rather than
    # replacing or clobbering what was already there.
    assert sibling_token in connected_api._moves_in_progress[("ABCDEF", "10")]
    assert len(connected_api._moves_in_progress[("ABCDEF", "10")]) == 2

    connected_api._handle_message("t1")  # accepted - triggers the resend too

    assert await asyncio.wait_for(task, timeout=1) is True
    # This call's own token is cleaned up by the detached resend task
    # spawned above, not by control_blind_with_retry()'s own `finally` any
    # more - see this test's own docstring.
    await connected_api.hass.async_block_till_done()
    assert connected_api._moves_in_progress == {("ABCDEF", "10"): {sibling_token}}
    assert ("ABCDEF", "10") not in connected_api._move_cancel_requested

    # The stand-in's own claim is still there, so this must still find
    # something to cancel - exactly what the original plain-set
    # implementation could no longer guarantee once this call's own
    # finally had run.
    connected_api.cancel_pending_move("ABCDEF", "10")

    assert connected_api._move_cancel_requested == {("ABCDEF", "10"): {sibling_token}}


async def test_a_fresh_call_is_unaffected_by_a_stale_cancellation(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stop aimed at earlier, still-draining siblings must not also catch
    a brand new, unrelated call that only starts afterwards.

    Concrete scenario: two concurrent calls A and B for device "X" are
    both in flight; a stop is requested while both are live; A notices
    and exits, but B is still genuinely retrying or about to resend, so
    the cancellation correctly has to stay pending for X. If a brand new
    call C for the exact same device starts in that window - nobody
    asked to cancel C, it did not even exist yet when the stop was
    requested - a device-wide cancellation flag would make C's very
    first check see "X has a pending cancellation" and give up
    immediately, before ever writing anything, even though that
    cancellation was never meant for it.

    Fixed by snapshotting, at the moment cancel_pending_move() runs,
    exactly which call *tokens* are active for that device right then (see
    _move_cancel_requested's own comment in __init__) - a call that
    registers its own token only afterwards is simply never in that
    snapshot, however long an earlier, genuinely-targeted sibling takes to
    actually exit.

    Modelled the same way test_cancel_pending_move_reaches_a_still_
    running_call_after_a_sibling_exits above does: a still-in-flight
    sibling is stood in for directly, rather than orchestrated as a second
    real concurrent task, to stay deterministic (same reasoning as that
    test's own docstring). cancel_pending_move() is called while only that
    stand-in is "in flight" - exactly what it snapshots - and only *then*
    does the real call under test start, mirroring "C starts after the
    stop was already requested for A/B". It must run to completion
    unaffected: no immediate return, its command actually reaches the
    wire, and it succeeds once accepted - and the stand-in's own
    cancellation must still be exactly what it was, proving the fresh
    call's success was not an accident of its own entry or exit disturbing
    the sibling's unrelated bookkeeping.
    """
    real_sleep = asyncio.sleep

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    # Stands in for an earlier, still-in-flight sibling call for this exact
    # device_id that a stop has already been requested for.
    sibling_token = object()
    connected_api._moves_in_progress[("ABCDEF", "10")] = {sibling_token}
    connected_api.cancel_pending_move("ABCDEF", "10")
    assert connected_api._move_cancel_requested == {("ABCDEF", "10"): {sibling_token}}

    # Only now does a brand new, unrelated call for the same device start -
    # strictly after the cancellation above was already snapshotted.
    task = asyncio.ensure_future(
        connected_api.control_blind_with_retry("10", CMD_UP, device_id="ABCDEF")
    )
    await _run_until(lambda: len(written(connected_api)) == 1)
    connected_api._handle_message("t1")  # accepted - triggers both resends too

    assert await asyncio.wait_for(task, timeout=1) is True
    # The two resends now run in their own detached task (see
    # _send_move_resends_and_cleanup()) rather than inline before this
    # same return - wait for it before counting writes.
    await connected_api.hass.async_block_till_done()
    assert len(written(connected_api)) == 3  # primary write + its two resends

    # The sibling's own stale cancellation is untouched by any of this -
    # proving the fresh call's own success was not caused by its own
    # entry/exit accidentally clearing or disturbing the sibling's
    # unrelated cancellation.
    assert connected_api._move_cancel_requested == {("ABCDEF", "10"): {sibling_token}}


# ---------------------------------------------------------------------------
# teach_motor(): the two-phase (teach_60, finish_40) remote-assisted teach
# sequence used by Developer Tools' own teach_motor step - config_flow.py's
# own tests only ever exercise this through that call site, never
# teach_motor() itself in isolation.
# ---------------------------------------------------------------------------


async def test_teach_motor_sends_teach_then_finish_and_returns_true(
    connected_api: SchellenbergUsbApi,
) -> None:
    assert (
        await connected_api.teach_motor(
            "10", device_id="ABCDEF", source="developer_tools"
        )
        is True
    )
    assert written(connected_api) == [
        f"{CMD_TRANSMIT}109{CMD_PAIR}0000\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}109{CMD_ALLOW_PAIRING}0000\r\n".encode("ascii"),
    ]


async def test_teach_motor_blocked_while_disconnected(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._is_connected = False

    assert await connected_api.teach_motor("10", device_id="ABCDEF") is False
    assert written(connected_api) == []


async def test_teach_motor_returns_false_when_first_phase_write_fails(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A transport failure on teach_60 itself must stop the sequence there.

    finish_40 must never be attempted once the first phase's own write
    failed - sending it alone, without the matching teach_60, would not
    match the documented 60-then-40 pairing sequence.
    """
    connected_api._transport.write = Mock(  # type: ignore[method-assign,union-attr]
        side_effect=OSError("gone")
    )

    assert await connected_api.teach_motor("10", device_id="ABCDEF") is False
    assert written(connected_api) == []


async def test_teach_motor_latches_busy_when_ack_wait_times_out(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teach must latch busy the same way send_command()'s own retry cycle
    does when the stick never reports its transmitter idle - here that is
    teach_motor()'s own _wait_for_transmitter_idle() call between phases,
    not the busy/retry cycle, so it needs its own coverage.
    """

    async def _time_out_without_awaiting(
        coro: Coroutine[Any, Any, Any], *_args: Any, **_kwargs: Any
    ) -> None:
        # asyncio.wait_for is replaced wholesale below, so the coroutine the
        # real wait_for would normally await (self._transmitter_idle.wait())
        # is instead just handed to this side_effect and never awaited by
        # anything. Closing it here disposes of it cleanly, avoiding a
        # "coroutine was never awaited" warning, while still raising
        # TimeoutError to simulate an immediate timeout.
        coro.close()
        raise TimeoutError

    connected_api._transmitter_idle.clear()
    monkeypatch.setattr(
        asyncio, "wait_for", AsyncMock(side_effect=_time_out_without_awaiting)
    )

    assert connected_api.busy_latched is False
    assert await connected_api.teach_motor("10", device_id="ABCDEF") is False
    assert connected_api.busy_latched is True
    # finish_40 must never be sent once teach_60's own ACK wait timed out.
    assert written(connected_api) == [
        f"{CMD_TRANSMIT}109{CMD_PAIR}0000\r\n".encode("ascii")
    ]


async def test_teach_motor_blocks_a_concurrent_move_until_it_finishes(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A move racing teach_motor()'s own two-phase write must be refused.

    teach_motor() deliberately never touches _device_mode - the stick's
    own hardware mode genuinely does not change here, only the physical
    remote's does, see teach_motor()'s own comment - so pairing_active is
    the only signal _transmit_capability_block_reason() has to tell a
    teach sequence is still in flight. Before this was added, control_blind()
    saw neither signal set and sent straight through, racing teach_motor()'s
    own send_command() writes for the stick's one RF transmitter - the same
    class of bug _move_lock exists to close for move-vs-move, just never
    closed for teach-vs-move.
    """
    connected_api._transmitter_idle.clear()  # force a park between phases

    assert connected_api.pairing_active is False
    task = asyncio.ensure_future(connected_api.teach_motor("10", device_id="ABCDEF"))
    await asyncio.sleep(0)  # real yield: let teach_60 write, then park on idle

    assert connected_api.pairing_active is True
    # A different, otherwise-unrelated blind must be blocked too - this is
    # a stick-wide signal, not scoped to the device being taught.
    assert await connected_api.control_blind("20", CMD_UP) is False
    assert written(connected_api) == [
        f"{CMD_TRANSMIT}109{CMD_PAIR}0000\r\n".encode("ascii")
    ]

    connected_api._transmitter_idle.set()  # let the parked wait resolve
    assert await task is True

    # Cleared again once the sequence finishes, so a blocked teach can
    # never leave every blind permanently stuck behind it.
    assert connected_api.pairing_active is False
    assert await connected_api.control_blind("20", CMD_UP) is True


async def test_teach_motor_clears_pairing_active_even_when_a_phase_fails(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A failed teach must not leave every blind permanently blocked.

    Covers the finally block's own reason for existing: an early return
    from inside the try (a failed write here) must still clear
    pairing_active, the same way it already does on the clean-success
    path above.
    """
    connected_api._transport.write = Mock(  # type: ignore[method-assign,union-attr]
        side_effect=OSError("gone")
    )

    assert await connected_api.teach_motor("10", device_id="ABCDEF") is False
    assert connected_api.pairing_active is False

    connected_api._transport.write = Mock()  # type: ignore[method-assign,union-attr]
    assert await connected_api.control_blind("20", CMD_UP) is True


# ---------------------------------------------------------------------------
# pair_device_and_wait(): listens for an unknown transmitter's frame, then
# runs the same teach_60/finish_40 sequence on a freshly assigned enum.
# Every config_flow.py pairing test monkeypatches this method outright
# (a controlled (device_id, enum) return value for branching), so its own
# wait/timeout/teach logic had no coverage anywhere before this.
# ---------------------------------------------------------------------------


async def test_pair_device_and_wait_success_sends_teach_then_finish(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = asyncio.ensure_future(connected_api.pair_device_and_wait())
    await asyncio.sleep(0)  # real yield: let it send "sp" and park on the future
    assert written(connected_api) == [f"{CMD_GET_PARAM_P}\r\n".encode("ascii")]

    # The teach/finish phase pacing (and the stick ACK waits backing it)
    # would otherwise sleep for real here; patch only now, after the task
    # is already parked on the still-unresolved pairing future, so this
    # does not swallow the real yield above.
    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    # Simulates an "sl" pairing/list response frame from a new transmitter.
    connected_api._handle_message("sl00BEABCDEF")

    result = await task

    assert result == ("ABCDEF", f"{PAIRING_DEVICE_ENUM_START:02X}")
    enum = result[1]
    assert written(connected_api) == [
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}{enum}9{CMD_PAIR}0000\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}{enum}9{CMD_ALLOW_PAIRING}0000\r\n".encode("ascii"),
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # "sp" again: stop-pairing cleanup
    ]
    assert connected_api.pairing_active is False


async def test_pair_device_and_wait_falls_back_when_standard_finish_payload_fails(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end version of
    test_send_allow_pairing_fallbacks_stops_at_first_success: when the
    stick never confirms the standard "0000"-padded finish_40 payload,
    pair_device_and_wait() itself (not just the fallback helper in
    isolation) falls through to _send_allow_pairing_fallbacks() and
    still succeeds, rather than failing the whole pairing attempt the
    moment the standard payload alone does not land - this is the actual
    behavior change requested: a person should not have to repair a
    motor from scratch just because the standard payload's own ACK
    didn't come back.
    """
    task = asyncio.ensure_future(connected_api.pair_device_and_wait())
    await asyncio.sleep(0)
    assert written(connected_api) == [f"{CMD_GET_PARAM_P}\r\n".encode("ascii")]

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)

    real_wait_for_idle = connected_api._wait_for_transmitter_idle

    async def fails_only_the_standard_finish_payload(reason: str) -> bool:
        # No call site in pair_device_and_wait()/_send_allow_pairing_
        # fallbacks() ever passes timeout= explicitly (both always rely
        # on _wait_for_transmitter_idle()'s own default) - forwarding
        # only "reason" here keeps this monkeypatch's signature an exact
        # match for every real call it intercepts, rather than a **kwargs
        # passthrough mypy cannot verify matches the real method's
        # keyword-only "timeout: float" parameter.
        if reason == "finishing pairing phase finish_40":
            return False
        return await real_wait_for_idle(reason)

    monkeypatch.setattr(
        connected_api,
        "_wait_for_transmitter_idle",
        fails_only_the_standard_finish_payload,
    )

    connected_api._handle_message("sl00BEABCDEF")

    result = await task

    assert result == ("ABCDEF", f"{PAIRING_DEVICE_ENUM_START:02X}")
    enum = result[1]
    assert written(connected_api) == [
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}{enum}9{CMD_PAIR}0000\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}{enum}9{CMD_ALLOW_PAIRING}0000\r\n".encode("ascii"),
        # The standard payload's own ACK never arrived, so the two
        # fallback variants are sent next - here the first one succeeds.
        f"{CMD_TRANSMIT}{enum}9{CMD_ALLOW_PAIRING}00\r\n".encode("ascii"),
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # "sp" again: stop-pairing cleanup
    ]
    assert connected_api.pairing_active is False


async def test_send_allow_pairing_fallbacks_stops_at_first_success(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_send_allow_pairing_fallbacks() is only reached after the standard
    "0000"-padded 0x40 payload (pair_device_and_wait()'s own, unchanged
    first attempt - not part of this method at all) has already failed.
    It then tries a "00"-padded payload, and only a bare one after that -
    stopping at whichever one the stick actually acknowledges rather
    than always sending both. There is no real old-firmware hardware in
    this project's own test fixtures to exercise this against (see the
    method's own docstring), so this drives _wait_for_transmitter_idle()
    directly instead: confirmed on the very first fallback call, so the
    bare-"40" variant is never even sent.
    """

    async def confirms_immediately(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(
        connected_api, "_wait_for_transmitter_idle", confirms_immediately
    )

    result = await connected_api._send_allow_pairing_fallbacks("10", source="pairing")

    assert result == f"{CMD_TRANSMIT}109{CMD_ALLOW_PAIRING}00"
    assert written(connected_api) == [
        f"{CMD_TRANSMIT}109{CMD_ALLOW_PAIRING}00\r\n".encode("ascii"),
    ]


async def test_send_allow_pairing_fallbacks_returns_none_when_both_fail(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both fallback payload variants exhausted without a confirmation ->
    None, so pair_device_and_wait() raises its usual ConnectionError
    instead of silently treating an unresponsive motor as paired.
    """

    async def never_idle(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(connected_api, "_wait_for_transmitter_idle", never_idle)

    result = await connected_api._send_allow_pairing_fallbacks("10", source="pairing")

    assert result is None
    assert written(connected_api) == [
        f"{CMD_TRANSMIT}109{CMD_ALLOW_PAIRING}00\r\n".encode("ascii"),
        f"{CMD_TRANSMIT}109{CMD_ALLOW_PAIRING}\r\n".encode("ascii"),
    ]


async def test_pair_device_and_wait_returns_none_when_not_transmit_capable(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._is_connected = False

    assert await connected_api.pair_device_and_wait() is None
    assert written(connected_api) == []


async def test_pair_device_and_wait_refuses_a_second_concurrent_pairing(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    assert await connected_api.pair_device_and_wait() is None
    assert written(connected_api) == []


async def test_pair_device_and_wait_times_out_when_nothing_responds(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_module, "PAIRING_TIMEOUT", 0.01)

    result = await connected_api.pair_device_and_wait()

    assert result is None
    assert connected_api.pairing_active is False
    assert connected_api.pairing_interrupted_by_disconnect is False


async def test_pair_device_and_wait_flags_disconnect_during_wait(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A hub-wide reload (triggered by a *different* blind's own subentry
    add/edit, not necessarily anything about this pairing attempt - or the
    integration unloading, a Core stop/restart, or an explicit stick
    reset) calls disconnect() while this is still waiting for a device ID.
    disconnect() injects a ConnectionError into _pairing_future for
    exactly this reason - config_flow.py needs to tell this apart from an
    ordinary timeout (see pairing_interrupted_by_disconnect's own
    docstring), since neither this attempt nor the device being paired
    did anything wrong.
    """
    task = asyncio.ensure_future(connected_api.pair_device_and_wait())
    await asyncio.sleep(0)  # real yield: let it send "sp" and park on the future

    await connected_api.disconnect()
    result = await task

    assert result is None
    assert connected_api.pairing_interrupted_by_disconnect is True


async def test_pair_device_and_wait_does_not_flag_a_real_connection_loss(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A genuine, unexpected connection loss (handle_connection_lost(),
    e.g. the stick being unplugged) injects the exact same ConnectionError
    into _pairing_future that an intentional disconnect() does - but it's
    a real, separate problem, not "something else reloaded/unloaded the
    hub", so it must NOT set pairing_interrupted_by_disconnect: left
    reporting the existing generic pairing_timeout message, same as
    before this fix.
    """
    task = asyncio.ensure_future(connected_api.pair_device_and_wait())
    await asyncio.sleep(0)  # real yield: let it send "sp" and park on the future

    connected_api.handle_connection_lost(
        connected_api._protocol,  # type: ignore[arg-type]
        Exception("gone"),
    )
    result = await task

    assert result is None
    assert connected_api.pairing_interrupted_by_disconnect is False
    # A reconnect was scheduled as a result; don't leave it pending past
    # the end of the test.
    connected_api._cancel_scheduled_reconnect()


async def test_stop_pairing_mode_restores_listening_from_the_write_alone(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Leaving pairing mode must not get the stick stuck on "unknown" mode.

    "sp" (CMD_GET_PARAM_P) is not an RF transmission (see send_command()'s
    own is_transmit comment), so it never gets a real t1/t0 ACK back.
    _stop_pairing_mode() therefore decides _device_mode from the "sp"
    write succeeding alone, with no ACK wait at all - the same way
    _enter_listening_mode() already trusts a successful "hello" write.
    An earlier version instead waited for an idle confirmation that "sp"
    structurally can't produce, and downgraded _device_mode to "unknown"
    whenever that wait timed out even though "sp" itself had already
    succeeded, which then blocked every later pairing attempt via
    _transmit_capability_block_reason()'s "wrong_mode:unknown".
    """
    connected_api._pairing_active = True
    connected_api._device_mode = "pairing"

    await connected_api._stop_pairing_mode()

    assert written(connected_api) == [f"{CMD_GET_PARAM_P}\r\n".encode("ascii")]
    assert connected_api.pairing_active is False
    assert connected_api._device_mode == "listening"


async def test_pair_device_and_wait_timeout_leaves_stick_able_to_pair_again(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pairing timeout must never block the next attempt.

    If _stop_pairing_mode()'s cleanup left _device_mode stuck on
    "unknown" because an idle-confirmation wait it awaited timed out -
    even though the "sp" stop-pairing write itself had already succeeded
    - _is_transmit_capable() would reject every subsequent
    pair_device_and_wait() call instantly on "wrong_mode:unknown". That
    wait is gone now (see _stop_pairing_mode's docstring), but this test
    stays as a regression guard on the user-visible symptom.
    """
    monkeypatch.setattr(api_module, "PAIRING_TIMEOUT", 0.01)

    first_result = await connected_api.pair_device_and_wait()

    assert first_result is None
    assert connected_api._device_mode == "listening"
    assert connected_api._is_transmit_capable() is True

    # The actual symptom: a second attempt must genuinely retry (send "sp"
    # to enter pairing again) instead of being rejected before it starts.
    second_result = await connected_api.pair_device_and_wait()

    assert second_result is None
    assert written(connected_api) == [
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # 1st attempt: enter pairing
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # 1st attempt: stop-pairing cleanup
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # 2nd attempt: enter pairing again
        f"{CMD_GET_PARAM_P}\r\n".encode("ascii"),  # 2nd attempt: stop-pairing cleanup
    ]


# ---------------------------------------------------------------------------
# initialize_next_device_enum(): the "next free enum" computation
# pair_device_and_wait() calls to decide which address to teach a brand
# new device. Must never reissue an enum that is still in use, or a test
# blind's live motor test during pairing could move a different,
# already-paired blind too. See this method's own docstring for the
# mechanism; the fix is exercised below.
# ---------------------------------------------------------------------------


def test_initialize_next_device_enum_starts_at_pairing_start_with_nothing_registered(
    connected_api: SchellenbergUsbApi,
) -> None:
    assert (
        connected_api.initialize_next_device_enum()
        == f"{PAIRING_DEVICE_ENUM_START:02X}"
    )


def test_initialize_next_device_enum_skips_past_the_highest_registered_device(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api.register_entity("AAAAAA", "10", "Living Room Blind")
    connected_api.register_entity("BBBBBB", "15", "Bedroom Blind")

    assert connected_api.initialize_next_device_enum() == "16"


def test_initialize_next_device_enum_never_reissues_an_enum_from_an_abandoned_pairing(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression test: an enum must never be reissued while still live.

    Teaching a test blind, then aborting the pairing flow before it was
    ever saved, used to leave this method with no memory that the enum
    it had just handed out was already taught to a real motor over RF -
    see its own docstring for why that teach cannot be undone. The very
    next pairing attempt would then compute and re-teach that identical
    enum to a second motor, binding two different physical blinds to the
    same address - after which a command to either one moved both.

    Simulated here exactly as it happens in practice: _registered_devices
    stays completely empty across both calls, since neither attempt ever
    reaches _finish_pairing() (config_flow.py) - the only thing that
    would actually add an entry there.
    """
    first_issued = connected_api.initialize_next_device_enum()

    second_issued = connected_api.initialize_next_device_enum()

    assert second_issued != first_issued
    assert int(second_issued, 16) == int(first_issued, 16) + 1


def test_register_entity_status_identity_collision_raises_a_repair_issue(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A reassigned status identity now also raises a repair issue."""
    connected_api.register_entity("AAAAAA", "10", "Living Room Blind")

    connected_api.register_entity("AAAAAA", "10", "Bedroom Blind")

    issue = issue_registry.async_get(connected_api.hass).async_get_issue(
        DOMAIN, "status_identity_collision_AAAAAA_10"
    )
    assert issue is not None
    assert issue.translation_placeholders == {
        "identity": "AAAAAA/10",
        "previous_entity": "Living Room Blind",
        "new_entity": "Bedroom Blind",
    }


def test_register_entity_status_identity_collision_clears_once_resolved(
    connected_api: SchellenbergUsbApi,
    connected_api_factory: Callable[..., SchellenbergUsbApi],
) -> None:
    """A collision issue must not outlive the collision that raised it.

    Regression test: raising the "status_identity_collision" repair issue
    had no matching cleanup anywhere in the integration, so once raised it
    stayed in Settings -> System -> Repairs forever - surviving even a
    reload/restart that happened with the conflict already fixed, since
    nothing ever called ir.async_delete_issue() for it. register_entity()
    runs once per entity on every hub setup, so the fix for this is to
    treat a registration pass that finds *no* collision as the signal to
    clear any issue a previous pass may have raised for that identity.

    Simulated here as the real-world fix would actually happen: the user
    corrects "Bedroom Blind"'s status identity away from the one it
    collided on, and the hub reloads. A reload tears down the old
    SchellenbergUsbApi entirely and builds a fresh one with empty
    _registered_entity_keys/_registered_devices - unlike re-calling
    register_entity() again on the *same* instance, which would just
    collide a second time in the opposite direction and defeat the point
    of this test - so the "after" half uses a second, independent api
    instance from connected_api_factory, sharing the same hass (and so
    the same issue registry) the way a real reload would.
    """
    connected_api.register_entity("AAAAAA", "10", "Living Room Blind")
    connected_api.register_entity("AAAAAA", "10", "Bedroom Blind")
    registry = issue_registry.async_get(connected_api.hass)
    assert registry.async_get_issue(DOMAIN, "status_identity_collision_AAAAAA_10")

    # Simulate the reload a fixed configuration triggers: a fresh api
    # instance (empty registries, same hass) registers every entity again,
    # "Bedroom Blind" now on a different, non-colliding identity.
    reloaded_api = connected_api_factory()
    reloaded_api.register_entity("AAAAAA", "10", "Living Room Blind")
    reloaded_api.register_entity("BBBBBB", "20", "Bedroom Blind")

    assert (
        registry.async_get_issue(DOMAIN, "status_identity_collision_AAAAAA_10") is None
    )


def test_register_entity_without_a_collision_never_raises_an_issue(
    connected_api: SchellenbergUsbApi,
) -> None:
    """An ordinary, collision-free registration must not touch the registry.

    Covers the "no collision" branch of _register_status_identity() on an
    identity that was never registered before at all - distinct from the
    reload case above, where an issue already existed and had to be
    cleared. async_delete_issue() is a documented no-op when no matching
    issue exists, so this should be unaffected either way, but asserting
    it explicitly guards against a future change making that call
    conditional on an issue actually existing.
    """
    connected_api.register_entity("AAAAAA", "10", "Living Room Blind")

    registry = issue_registry.async_get(connected_api.hass)
    assert (
        registry.async_get_issue(DOMAIN, "status_identity_collision_AAAAAA_10") is None
    )


def test_initialize_next_device_enum_resumes_from_whichever_is_higher(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A registered device's own enum can still raise the floor after an
    earlier issuance too, not just before one - e.g. a blind paired
    through some other means, or restored from a subentry, whose enum
    happens to be higher than anything this connection has itself handed
    out so far.
    """
    first_issued = connected_api.initialize_next_device_enum()
    assert first_issued == f"{PAIRING_DEVICE_ENUM_START:02X}"

    connected_api.register_entity("AAAAAA", "50", "Living Room Blind")

    assert connected_api.initialize_next_device_enum() == "51"


def test_initialize_next_device_enum_tracks_every_enum_sharing_a_device_id(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A second cover sharing a device_id must not shadow the first one's enum.

    Regression test: a multi-channel remote's single sender ID can
    legitimately be the command identity of more than one cover, one per
    channel - but _registered_devices used to be a dict keyed by device_id
    alone, so registering a second cover on the same device_id silently
    overwrote the first cover's enum entry. initialize_next_device_enum()
    would then never see the overwritten enum as in use and could hand it
    out again to a third pairing attempt, binding two different motors to
    the same address.
    """
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")
    # Same device_id, lower enum, registered second - the old dict would
    # have forgotten "21" the moment this overwrote its one entry for it.
    connected_api.register_entity("EFE96F", "10", "Bedroom Blind")

    assert connected_api.initialize_next_device_enum() == "22"


# ---------------------------------------------------------------------------
# send_raw_transmit(): Developer Tools' raw-payload escape hatch. Also only
# ever exercised through config_flow.py's send_raw_command step before.
# ---------------------------------------------------------------------------


async def test_send_raw_transmit_rejects_an_invalid_payload(
    connected_api: SchellenbergUsbApi,
) -> None:
    with pytest.raises(ValueError):
        await connected_api.send_raw_transmit("not-a-valid-payload")
    assert written(connected_api) == []


async def test_send_raw_transmit_blocked_while_disconnected(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api._is_connected = False

    payload = f"{CMD_TRANSMIT}109{CMD_UP}0000"
    assert await connected_api.send_raw_transmit(payload) is False
    assert written(connected_api) == []


async def test_send_raw_transmit_success_normalizes_case_and_sends_payload(
    connected_api: SchellenbergUsbApi,
) -> None:
    payload = f"{CMD_TRANSMIT}109{CMD_UP}0000"
    mixed_case = "Ss" + payload[2:].lower()

    assert await connected_api.send_raw_transmit(mixed_case) is True
    assert written(connected_api) == [f"{payload}\r\n".encode("ascii")]


async def test_send_raw_transmit_blocks_a_concurrent_move_until_it_finishes(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A move racing send_raw_transmit()'s own write must be refused.

    send_raw_transmit() is not teach/pairing and never touches _device_mode
    either, so pairing_active is the only signal _transmit_capability_
    block_reason() has to tell a raw send is still in flight - the same
    reasoning, and the same fix, as teach_motor()'s own equivalent test.
    Before this was added, control_blind() saw neither signal set and sent
    straight through, racing this method's own send_command() write for the
    stick's one RF transmitter.
    """
    connected_api._transmitter_idle.clear()  # force a park after the write
    payload = f"{CMD_TRANSMIT}109{CMD_UP}0000"

    assert connected_api.pairing_active is False
    task = asyncio.ensure_future(connected_api.send_raw_transmit(payload))
    await asyncio.sleep(0)  # real yield: let it write, then park on idle

    assert connected_api.pairing_active is True
    # A different, otherwise-unrelated blind must be blocked too - this is
    # a stick-wide signal, not scoped to the raw payload's own device/enum.
    assert await connected_api.control_blind("20", CMD_UP) is False
    assert written(connected_api) == [f"{payload}\r\n".encode("ascii")]

    connected_api._transmitter_idle.set()  # let the parked wait resolve
    assert await task is True

    # Cleared again once the send finishes, so a blocked raw send can never
    # leave every blind permanently stuck behind it.
    assert connected_api.pairing_active is False
    assert await connected_api.control_blind("20", CMD_UP) is True


async def test_send_raw_transmit_clears_pairing_active_even_when_the_write_fails(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A failed raw send must not leave every blind permanently blocked.

    Covers the finally block's own reason for existing: an early return
    from inside the try (a failed write here) must still clear
    pairing_active, the same way it already does on the clean-success path
    above.
    """
    connected_api._transport.write = Mock(  # type: ignore[method-assign,union-attr]
        side_effect=OSError("gone")
    )
    payload = f"{CMD_TRANSMIT}109{CMD_UP}0000"

    assert await connected_api.send_raw_transmit(payload) is False
    assert connected_api.pairing_active is False

    connected_api._transport.write = Mock()  # type: ignore[method-assign,union-attr]
    assert await connected_api.control_blind("20", CMD_UP) is True


# ---------------------------------------------------------------------------
# _handle_message(): the "ss" status frame and the "RFTU_" verification
# reply. Every other test above feeds _handle_message() an ACK ("t1"/"t0"/
# "tE"), a device-ID reply ("sr..."), or a pairing-list reply ("sl...") -
# the "ss" frame (a real remote press or motor echo overheard on the
# channel) and "RFTU_" (the device-verification handshake's own reply) were
# never fed to it by any test. test_cover.py's own activity-event-handler
# tests fire the SIGNAL_DEVICE_EVENT dispatcher signal directly instead of
# through this parser, so the parsing itself - the only path by which a
# real remote press ever reaches a cover entity - had no coverage at all.
# ---------------------------------------------------------------------------


async def test_handle_message_ss_frame_updates_tracking_and_dispatches_signal(
    connected_api: SchellenbergUsbApi,
) -> None:
    connected_api.register_entity("ABCDEF", "10", "Living Room Blind")
    received: list[str] = []

    # A plain received.append would be seen as a non-@callback listener, so
    # async_dispatcher_send() hands it to the executor instead of calling it
    # inline - making the assertion below a race against that executor
    # thread. @callback marks it event-loop-safe so it runs synchronously.
    @callback
    def _on_event(command: str) -> None:
        received.append(command)

    async_dispatcher_connect(
        connected_api.hass, f"{SIGNAL_DEVICE_EVENT}_ABCDEF_10", _on_event
    )

    # ss + enum(10) + device_id(ABCDEF) + command(CMD_UP) +
    # remainder(00000000, unparsed - see api.py's own format comment)
    connected_api._handle_message("ss" + "10" + "ABCDEF" + CMD_UP + "00000000")

    frame = connected_api.get_last_received_for_identities([("ABCDEF", "10")])
    assert frame is not None
    assert frame["matched"] is True
    assert frame["identity_role"] == "primary"
    assert frame["interpreted_command"] == "open"
    assert frame["position_tracking"] is True
    tracking_frame = connected_api.get_last_primary_tracking_frame("ABCDEF", "10")
    assert tracking_frame is not None
    assert tracking_frame["command"] == CMD_UP
    assert received == [CMD_UP]


# Regression test: the command byte lives at message[10:12], right after
# the 6-char device id, not at message[14:16] (which was once documented
# as a 4-char "message incrementor" at [10:14] followed by a 2-char
# command). [10:12] gives exactly one stable value per real action;
# [14:16] varies even for the same physically-known button. The four raw
# frames below are copied verbatim from a real capture (one per distinct
# action, two different trigger sources: a SmartFriends box and a
# 5-channel remote), so this test fails if the parser ever regresses to
# the old, wrong offset.
@pytest.mark.parametrize(
    ("raw_frame", "expected_command", "expected_interpretation"),
    [
        # SmartFriends box, device 23/8FC96F. Old [14:16] read "02", "03"
        # and "04" for these three - as if three different commands had
        # been sent - instead of the one real command each actually was.
        ("ss238FC96F00260200EE", CMD_STOP, "stop"),
        ("ss238FC96F02260300ED", CMD_DOWN, "close"),
        ("ss238FC96F01260400ED", CMD_UP, "open"),
        # 5-channel remote, device 43/B891F6, broadcasting Allow Pairing.
        # Old [14:16] read "DB" here - not even one of the five recognized
        # command bytes in const.py.
        ("ss43B891F64025DB00C0", CMD_ALLOW_PAIRING, "unknown"),
    ],
)
def test_handle_message_ss_frame_command_byte_matches_issue_85_capture(
    connected_api: SchellenbergUsbApi,
    raw_frame: str,
    expected_command: str,
    expected_interpretation: str,
) -> None:
    connected_api._handle_message(raw_frame)

    enum = raw_frame[2:4]
    device_id = raw_frame[4:10]
    frame = connected_api.get_last_received_for_identities([(device_id, enum)])
    assert frame is not None
    assert frame["command"] == expected_command
    assert frame["interpreted_command"] == expected_interpretation


# Regression test: on some hardware, message[10:12] is a fixed value
# (here "1F") that never varies with the real action, so it cannot be
# the command field - message[14:16] is, varying correctly (00/01/02,
# matching stop/open/close). The four raw frames below are copied
# verbatim from a real capture (two devices, all three actions).
# _resolve_status_command() must keep reading the [10:12] hardware
# correctly (previous test) while also resolving these - see its
# docstring in api.py for why checking both positions against the known
# command set is reliable here.
@pytest.mark.parametrize(
    ("raw_frame", "expected_command", "expected_interpretation"),
    [
        ("ss096E568B1F820000C9", CMD_STOP, "stop"),
        ("ss096E568B1F820100C9", CMD_UP, "open"),
        ("ss096E568B1F820200CD", CMD_DOWN, "close"),
        ("ss090B49491F820000C9", CMD_STOP, "stop"),
    ],
)
def test_handle_message_ss_frame_command_byte_falls_back_for_1f82_hardware(
    connected_api: SchellenbergUsbApi,
    raw_frame: str,
    expected_command: str,
    expected_interpretation: str,
) -> None:
    connected_api._handle_message(raw_frame)

    enum = raw_frame[2:4]
    device_id = raw_frame[4:10]
    frame = connected_api.get_last_received_for_identities([(device_id, enum)])
    assert frame is not None
    assert frame["command"] == expected_command
    assert frame["interpreted_command"] == expected_interpretation


def test_handle_message_ss_frame_keeps_reporting_unknown_when_neither_position_decodes(
    connected_api: SchellenbergUsbApi,
) -> None:
    """When message[10:12] AND message[14:16] are both outside the known
    command set, the frame must keep reporting exactly what it did before
    this fallback existed - message[10:12]'s own raw value, interpreted as
    "unknown" - rather than the fallback inventing some other behavior for
    a frame nobody has ever captured and confirmed the meaning of.
    """
    # ss + enum(10) + device_id(ABCDEF) + "99" (not a known command) +
    # "00" (unused remainder) + "FF" (also not a known command) + "0000"
    connected_api._handle_message("ss10ABCDEF9900FF0000")

    frame = connected_api.get_last_received_for_identities([("ABCDEF", "10")])
    assert frame is not None
    assert frame["command"] == "99"
    assert frame["interpreted_command"] == "unknown"


async def test_handle_message_ss_frame_unmatched_device_skips_the_per_entity_signal(
    connected_api: SchellenbergUsbApi,
) -> None:
    """An "ss" frame from a device nobody registered still gets recorded
    (matched=False, for diagnostics), but the entity-specific signal only
    fires once something is actually registered for that exact
    device_id/enum (see the test above).
    """
    id_and_enum: list[str] = []

    # See the @callback note in the test above - without it this listener
    # would run on the executor, racing the assertion below instead of
    # being guaranteed to have run by the time _handle_message() returns.
    @callback
    def _on_id_and_enum(command: str) -> None:
        id_and_enum.append(command)

    async_dispatcher_connect(
        connected_api.hass, f"{SIGNAL_DEVICE_EVENT}_FEDCBA_20", _on_id_and_enum
    )

    connected_api._handle_message("ss" + "20" + "FEDCBA" + CMD_STOP + "00000000")

    frame = connected_api.get_last_received_for_identities([("FEDCBA", "20")])
    assert frame is not None
    assert frame["matched"] is False
    assert frame["identity_role"] == "unmatched"
    assert id_and_enum == []


# ---------------------------------------------------------------------------
# Group-key frames (GimpArm/schellenberg_usb#117): a Schellenberg remote's
# group key moves every motor taught to it with one RF frame, reusing the
# remote's own sender device_id but a different enum than any individual
# channel - confirmed on two independent real remotes, the channel enum's
# high nibble cleared (0x23 -> 0x03 in the issue report, 0x33 -> 0x03 on a
# real debug-log capture of this project's own 7953A7 "Küchenrolladen 2"),
# matching Hypfer's own notes (0x11..0x51 -> 0x01). See
# _find_group_registrations()'s own docstring in api.py.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("device_id", "channel_enum", "group_enum"),
    [
        # GimpArm/schellenberg_usb#117's own reporter: a 5-motor remote
        # whose single-channel enum is 23, group-key enum 03.
        ("AABBCC", "23", "03"),
        # This project's own real debug-log capture: Küchenrolladen 2,
        # single-channel enum 33, group-key enum 03, device_id 7953A7.
        ("7953A7", "33", "03"),
    ],
)
def test_handle_message_ss_frame_group_key_matches_registered_channel(
    connected_api: SchellenbergUsbApi,
    device_id: str,
    channel_enum: str,
    group_enum: str,
) -> None:
    """A frame whose enum is a registered channel's own enum with its high
    nibble cleared is recognized as that channel's group-key press:
    matched=True, identity_role="group" - not the plain "unmatched" an
    unrecognized enum would otherwise get (see the test just above).
    """
    connected_api.register_entity(device_id, channel_enum, "Küchenrolladen 2")

    connected_api._handle_message("ss" + group_enum + device_id + CMD_DOWN + "C80100A5")

    frame = connected_api.get_last_received_for_identities([(device_id, group_enum)])
    assert frame is not None
    assert frame["matched"] is True
    assert frame["identity_role"] == "group"
    assert frame["interpreted_command"] == "close"
    # A group frame is never this channel's own primary tracking frame -
    # see _apply_decoded_event()'s own "secondary identity activity"
    # handling, which this reuses unchanged.
    assert frame["position_tracking"] is False


async def test_handle_message_ss_frame_group_key_also_reaches_exact_match_squatter(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A real enum-23 channel and an ordinary cover coincidentally paired
    at exactly "03" (23's own reduced enum) are genuinely ambiguous on the
    wire for a real group-key frame at enum "03" - see
    _find_group_registrations()'s own docstring. Before this was fixed,
    the exact (device_id, enum) match for the "03" cover silently absorbed
    the frame as an ordinary frame of its own (identity_role="primary"),
    and the real enum-23 member never received anything at all - no error,
    no log anomaly, just a missing event. Both must now receive it: the
    "03" cover is still treated as itself (its own primary identity_role
    is unaffected), and the "23" cover must still get the group event on
    SIGNAL_GROUP_DEVICE_EVENT.
    """
    connected_api.register_entity("AAAAAA", "23", "Real Group Member")
    connected_api.register_entity("AAAAAA", "03", "Ordinary Squatter")

    received: list[str] = []

    @callback
    def _on_group(command: str) -> None:
        received.append(command)

    async_dispatcher_connect(
        connected_api.hass, f"{SIGNAL_GROUP_DEVICE_EVENT}_AAAAAA_23", _on_group
    )

    connected_api._handle_message("ss" + "03" + "AAAAAA" + CMD_DOWN + "C80100A5")

    # The real group member must still receive the group-key event.
    assert received == [CMD_DOWN]

    # The exact-match cover is treated as itself, unaffected by the
    # coincidental ambiguity - recorded under the frame's own raw identity
    # (AAAAAA, 03), with its usual "primary" role, exactly as if the "23"
    # cover never existed.
    exact_frame = connected_api.get_last_received_for_identities([("AAAAAA", "03")])
    assert exact_frame is not None
    assert exact_frame["identity_role"] == "primary"
    assert exact_frame["matched"] is True


# ---------------------------------------------------------------------------
# parse_motor_position_frame(): validates the separate, longer "sl" position
# report some motors send (see docs/motor-position.md), structurally distinct
# from the shorter "sl" pairing/list response _handle_message() already
# handles - both start with "sl" + a 6-hex device ID, but only a genuine
# 22-character position report also has the right flag/direction/fixed-byte
# layout; anything else (including that shorter pairing/list response)
# returns None.
# ---------------------------------------------------------------------------

_VALID_MOTOR_POSITION_FRAME = "sl00BEABCDEF60190000C9"


def test_parse_motor_position_frame_accepts_a_well_formed_frame() -> None:
    assert parse_motor_position_frame(_VALID_MOTOR_POSITION_FRAME) == (0x19, "00")


@pytest.mark.parametrize(
    ("raw_frame", "reason"),
    [
        ("sl00BEABCDEF60190000", "too short (21 chars)"),
        ("sl00BEABCDEF60190000C9AB", "too long (24 chars)"),
        ("ss00BEABCDEF60190000C9", "wrong prefix (ss, not sl)"),
        ("sl00BEABCDEF62190000C9", "unknown flag (62)"),
        ("sl00BEABCDEF60190300C9", "unknown direction (03)"),
        ("sl00BEABCDEF601900FFC9", "fixed byte is not 00"),
        ("sl00BEABCDEF60FF0000C9", "position out of range (0xFF = 255)"),
        # The shorter pairing/list response _handle_message() already
        # parses (see test_handle_message_sl_frame_dispatches_position_
        # only_for_the_longer_report below) - structurally a prefix of a
        # real position frame, never mistaken for one since it is shorter
        # than the required 22 characters.
        ("sl00BEABCDEF", "pairing/list response, not a position report"),
    ],
)
def test_parse_motor_position_frame_rejects_malformed_frames(
    raw_frame: str, reason: str
) -> None:
    assert parse_motor_position_frame(raw_frame) is None, reason


async def test_handle_message_sl_frame_dispatches_position_only_for_the_longer_report(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A genuine 22-character "sl" position report dispatches
    SIGNAL_MOTOR_POSITION_<device_id>; the separate, shorter "sl"
    pairing/list response does not (nothing there matches
    parse_motor_position_frame()'s own structural checks), and its own
    existing pairing-candidate handling keeps working unaffected either
    way - see api.py's own comment at this call site for how the two
    coexist.
    """
    reports: list[tuple[int, str]] = []

    @callback
    def _on_report(position: int, direction: str) -> None:
        reports.append((position, direction))

    async_dispatcher_connect(
        connected_api.hass, f"{SIGNAL_MOTOR_POSITION}_ABCDEF", _on_report
    )

    connected_api._handle_message("sl00BEABCDEF")  # shorter pairing/list response
    assert reports == []

    connected_api._handle_message(_VALID_MOTOR_POSITION_FRAME)
    assert reports == [(0x19, "00")]


async def test_handle_message_unmatched_frame_logs_at_debug_only(
    connected_api: SchellenbergUsbApi,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unmatched frame must log at debug, even with zero covers registered.

    Regression test: this used to log at WARNING whenever
    _registered_entity_keys was empty - which includes every fresh
    connection, before any cover has registered itself - so a household
    with other remotes sharing the same band logged a WARNING for every
    single one of their button presses, not just this integration's own.
    There is nothing actionable about an unmatched frame; it is routine RF
    traffic, not a problem to surface by default.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.api")
    assert (
        not connected_api._registered_entity_keys
    )  # the exact state that used to warn

    connected_api._handle_message("ss" + "20" + "FEDCBA" + CMD_STOP + "00000000")

    unmatched_records = [
        record
        for record in caplog.records
        if "no cover has this status identity" in record.message
    ]
    assert len(unmatched_records) == 1
    assert unmatched_records[0].levelno == logging.DEBUG


async def test_handle_message_ss_frame_resolves_pairing_future_for_unknown_device(
    connected_api: SchellenbergUsbApi,
) -> None:
    """While pair_device_and_wait() is listening, an "ss" frame from a
    device nobody has registered yet is treated as the pairing candidate:
    the pairing future resolves, and the function returns immediately
    afterwards - the diagnostic frame above is still recorded, but even
    the capture-wide signal further down is never reached, despite an
    open capture window that would otherwise guarantee it fires.
    """
    received: list[tuple[str, str, str]] = []

    @callback
    def _on_capture_event(device_id: str, enum: str, command: str) -> None:
        received.append((device_id, enum, command))

    async_dispatcher_connect(
        connected_api.hass, SIGNAL_DEVICE_EVENT_CAPTURE, _on_capture_event
    )
    connected_api.start_status_frame_capture(phase="opening")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message("ss" + "30" + "112233" + CMD_STOP + "00000000")

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "112233"
    assert received == []


async def test_handle_message_ss_frame_unknown_device_teach_command_is_weak(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A never-seen device_id is not automatically a strong candidate: an
    "ss" frame whose own command is CMD_PAIR or CMD_ALLOW_PAIRING is held
    as weak even with nothing registered anywhere yet.

    Regression test for the very first pairing ever attempted on a fresh
    hub (the "device_id_known_under_other_enum" check below has nothing
    to compare against yet, since _registered_entity_keys/
    _registered_devices are both still empty) - a real captured pairing
    session showed exactly this: an unrelated remote repeating its own
    CMD_ALLOW_PAIRING (0x40) frame roughly every 110ms - consistent with
    its programming button being held - was a "never seen" device_id just
    as much as the actual new motor would have been, and so used to be
    accepted on the very first such frame received after pairing mode
    went live, with no grace window at all. See test_handle_message_ss_
    frame_resolves_pairing_future_for_unknown_device above for the
    contrasting "never-seen device_id sending an ordinary movement
    command" case, which is still accepted immediately - the distinction
    this test exists to draw is about the command, not the device_id.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.01)
    assert not connected_api._registered_entity_keys
    assert not connected_api._registered_devices
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message(
        "ss" + "43" + "7953A7" + CMD_ALLOW_PAIRING + "00000000"
    )

    assert not connected_api._pairing_future.done()
    assert connected_api._pairing_weak_candidate_id == "7953A7"

    await asyncio.sleep(0.03)  # outlast the shortened grace window above

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "7953A7"


async def test_handle_message_ss_frame_unknown_device_pair_command_is_weak(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same as above, for CMD_PAIR (0x60) - the other teach-related command
    byte, sent by a remote itself being taught a new channel.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.05)
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message("ss" + "43" + "7953A7" + CMD_PAIR + "00000000")
    assert not connected_api._pairing_future.done()

    # A genuinely new device_id sending an ordinary movement command still
    # preempts it immediately, same as it would a device-id-based weak
    # candidate - see test_handle_message_ss_frame_stronger_candidate_
    # preempts_weak_one above.
    connected_api._handle_message("ss" + "08" + "5755AA" + CMD_DOWN + "00000000")

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "5755AA"


async def test_handle_message_ss_frame_pairs_second_channel_of_known_remote(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second channel of an already-paired remote must still pair -
    eventually, after its grace window elapses with nothing stronger
    turning up.

    Regression test: a hand transmitter that reuses one sender ID across
    all its channels - distinguished only by the enum byte - used to
    never get a second channel paired once the first was already
    registered, because the pairing-candidate check compared device_id
    alone, so every other channel of that same remote looked "already
    known" and the pairing future never resolved. Fixed for that case in
    v1.8.0, but that same "already known under a different enum" signal
    is now also treated as a *weak* pairing candidate (see
    PAIRING_WEAK_CANDIDATE_GRACE_SECONDS's own comment in const.py) -
    teaching a new channel onto this exact remote looks identical, at the
    protocol level, to that same remote's own unrelated chatter arriving
    while a *different*, brand-new motor is being paired directly. So this
    still pairs, but only after the grace window, not on the very first
    frame - see test_handle_message_ss_frame_resolves_pairing_future_for_
    unknown_device above for the "genuinely new device_id, no grace delay"
    case this one is deliberately different from.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.01)
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    # Same sender ID as the registered cover above, different channel/enum
    # ("51" vs "21") - the exact collision this test exists to catch.
    connected_api._handle_message("ss" + "51" + "EFE96F" + CMD_STOP + "00000000")

    # Not accepted on the spot - exactly the behavior this fix adds.
    assert not connected_api._pairing_future.done()
    assert connected_api._pairing_weak_candidate_id == "EFE96F"

    await asyncio.sleep(0.03)  # outlast the shortened grace window above

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "EFE96F"


async def test_handle_message_ss_frame_group_key_is_never_a_pairing_candidate(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A group-key press for an already-registered, different cover must
    reach that cover's SIGNAL_GROUP_DEVICE_EVENT even while an unrelated
    pairing attempt is open, not be swallowed as a weak pairing candidate.

    Found in review: a group-key frame reuses its remote's device_id at a
    *different*, reduced enum (see _find_group_registrations()'s own
    docstring), so it has no exact (device_id, enum) match of its own -
    exactly the shape the weak-candidate check above treats as a possible
    new device. device_id_known_under_other_enum is necessarily true for
    it too (group_registrations can only find a match by device_id in the
    first place), so without this exclusion such a frame fell straight
    into the weak-candidate path and returned before ever reaching the
    group-event dispatch - silently dropping a real press meant for an
    already-working cover for as long as pairing stayed open, and
    eventually risking the remote's own device_id being accepted as the
    new blind's pairing candidate instead if nothing else arrived in time.
    """
    connected_api.register_entity("AAAAAA", "23", "Real Group Member")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    received: list[str] = []

    @callback
    def _on_group(command: str) -> None:
        received.append(command)

    async_dispatcher_connect(
        connected_api.hass, f"{SIGNAL_GROUP_DEVICE_EVENT}_AAAAAA_23", _on_group
    )

    # "03" is "23"'s own reduced group enum (high nibble cleared) - a
    # group-key press for the registered "23" channel, not a new device.
    connected_api._handle_message("ss" + "03" + "AAAAAA" + CMD_DOWN + "00000000")

    assert received == [CMD_DOWN]
    assert not connected_api._pairing_future.done()
    assert connected_api._pairing_weak_candidate_id is None


async def test_handle_message_ss_frame_sl_response_preempts_pending_weak_candidate(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real motor's own "sl" response must win immediately over an
    already-pending weak "ss" candidate, instead of racing its grace
    window - this is the actual bug-report scenario: an already-paired
    remote's own CMD_ALLOW_PAIRING chatter on a not-yet-used channel
    arriving before the real new motor's own "sl" list response.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.05)
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message(
        "ss" + "51" + "EFE96F" + CMD_ALLOW_PAIRING + "00000000"
    )
    assert not connected_api._pairing_future.done()
    assert connected_api._pairing_weak_candidate_id == "EFE96F"

    connected_api._handle_message("sl0000" + "5755AA" + "IGNORED")

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "5755AA"
    assert connected_api._pairing_grace_task is None

    # The weak candidate's own grace task must not go on to resolve the
    # future a second time once its window elapses.
    await asyncio.sleep(0.1)
    assert connected_api._pairing_future.result() == "5755AA"


async def test_handle_message_sl_motor_position_report_never_resolves_pairing(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A genuine "sl" motor-position report must never be accepted as a
    pairing candidate, even though a bare "sl" pairing/list response from
    an unrecognized device_id is accepted immediately.

    Regression test: the pairing-candidate branch below the "sl" handler's
    motor_report dispatch used to run unconditionally, so an entirely
    unrelated, already-registered blind's own routine position report -
    structurally indistinguishable from "a device announcing itself,
    unambiguous evidence of a genuine pairing attempt" purely by virtue of
    being an "sl" frame - could hijack a concurrent, unrelated pairing
    attempt the moment that other blind happened to move. A position
    report is validated by parse_motor_position_frame() before this ever
    runs, so it is already known this is routine status traffic, not a
    pairing announcement.
    """
    connected_api.register_entity("ABCDEF", "10", "Living Room Blind")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message(_VALID_MOTOR_POSITION_FRAME)

    assert not connected_api._pairing_future.done()


async def test_handle_message_ss_frame_stronger_candidate_preempts_weak_one(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely new device_id arriving mid-grace-window must win over an
    already-pending weak candidate - the same bug-report scenario as the
    "sl" case above, but with the motor's own status frame arriving
    instead of its "sl" response.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.05)
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message(
        "ss" + "51" + "EFE96F" + CMD_ALLOW_PAIRING + "00000000"
    )
    assert not connected_api._pairing_future.done()

    connected_api._handle_message("ss" + "08" + "5755AA" + CMD_DOWN + "00000000")

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "5755AA"

    await asyncio.sleep(0.1)  # letting the original grace task elapse too
    assert connected_api._pairing_future.result() == "5755AA"


async def test_handle_message_ss_frame_later_weak_candidate_replaces_earlier_one(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second, different weak candidate seen before the first one's grace
    window elapses must be the one eventually accepted - _resolve_pairing_
    after_grace() re-reads the current weak candidate at wake-up time
    rather than closing over the one that started the task.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 0.05)
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")
    connected_api.register_entity("AABBCC", "15", "Kitchen Blind")
    connected_api._pairing_future = connected_api.hass.loop.create_future()

    connected_api._handle_message(
        "ss" + "51" + "EFE96F" + CMD_ALLOW_PAIRING + "00000000"
    )
    assert connected_api._pairing_weak_candidate_id == "EFE96F"

    connected_api._handle_message(
        "ss" + "52" + "AABBCC" + CMD_ALLOW_PAIRING + "00000000"
    )
    assert connected_api._pairing_weak_candidate_id == "AABBCC"

    await asyncio.sleep(0.1)

    assert connected_api._pairing_future.done()
    assert connected_api._pairing_future.result() == "AABBCC"


async def test_pairing_finally_cancels_a_still_pending_grace_task(
    connected_api: SchellenbergUsbApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pair_device_and_wait()'s own `finally` block must stop a still-
    running grace countdown rather than letting it fire later against a
    future from an attempt that has already ended - see
    _cancel_pairing_grace_task()'s own docstring. Exercised here via the
    overall pairing timeout firing first (PAIRING_TIMEOUT, shortened well
    below the grace window), the same ending test_pair_device_and_wait_
    times_out_when_nothing_responds above already covers for the no-
    candidate-at-all case.
    """
    monkeypatch.setattr(api_module, "PAIRING_WEAK_CANDIDATE_GRACE_SECONDS", 10)
    monkeypatch.setattr(api_module, "PAIRING_TIMEOUT", 0.02)
    connected_api.register_entity("EFE96F", "21", "Living Room Blind")

    task = asyncio.ensure_future(connected_api.pair_device_and_wait())
    await asyncio.sleep(0)  # real yield: let it send "sp" and park on the future

    connected_api._handle_message(
        "ss" + "51" + "EFE96F" + CMD_ALLOW_PAIRING + "00000000"
    )
    grace_task = connected_api._pairing_grace_task
    assert grace_task is not None
    assert not grace_task.done()

    result = await task  # times out well before the 10s grace window would fire

    assert result is None
    assert connected_api._pairing_grace_task is None
    assert connected_api._pairing_weak_candidate_id is None
    # _resolve_pairing_after_grace() itself catches CancelledError and
    # returns cleanly rather than re-raising (see its own docstring), so
    # the task ends up done with a plain None result, not in the
    # "cancelled" state asyncio.Task.cancelled() reports - the behavior
    # actually worth asserting is that cancel() interrupted its 10s sleep
    # immediately instead of leaving it to run to completion.
    await asyncio.sleep(0)  # let the cancellation actually propagate
    assert grace_task.done()
    assert grace_task.exception() is None
    assert grace_task.result() is None


async def test_handle_message_ss_frame_skips_capture_signal_when_no_capture_active(
    connected_api: SchellenbergUsbApi,
) -> None:
    """No status-frame capture window is open, so SIGNAL_DEVICE_EVENT_CAPTURE
    must not fire - only the two existing, identity-specific signals may.
    """
    received: list[tuple[str, str, str]] = []

    @callback
    def _on_capture_event(device_id: str, enum: str, command: str) -> None:
        received.append((device_id, enum, command))

    async_dispatcher_connect(
        connected_api.hass, SIGNAL_DEVICE_EVENT_CAPTURE, _on_capture_event
    )

    connected_api._handle_message("ss" + "10" + "ABCDEF" + CMD_UP + "00000000")

    assert received == []


async def test_handle_message_ss_frame_broadcasts_capture_signal_during_capture(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression test for the calibration root-cause fix: while a status-
    frame capture window is open (calibration, remote-status discovery,
    teach_motor), every "ss" frame must also go out on the capture-wide
    SIGNAL_DEVICE_EVENT_CAPTURE signal - independent of normalized_device_id
    and of whether anything is registered for it - so
    options_flow_calibration.py's movement-wait listeners can still see a
    device whose status identity differs from the command/pairing identity
    they are keyed to (see SIGNAL_DEVICE_EVENT_CAPTURE's own comment in
    const.py).
    """
    received: list[tuple[str, str, str]] = []

    @callback
    def _on_capture_event(device_id: str, enum: str, command: str) -> None:
        received.append((device_id, enum, command))

    async_dispatcher_connect(
        connected_api.hass, SIGNAL_DEVICE_EVENT_CAPTURE, _on_capture_event
    )
    connected_api.start_status_frame_capture(phase="opening")

    connected_api._handle_message("ss" + "10" + "FEDCBA" + CMD_UP + "00000000")

    assert received == [("FEDCBA", "10", CMD_UP)]


async def test_handle_message_caps_the_status_discovery_frame_list(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Regression: before this fix, a status-frame
    capture window (calibration, remote-status discovery, teach_motor) had
    no limit on how many frames it would record while open, so sustained
    RF interference for as long as the window stayed open (up to
    CALIBRATION_TIMEOUT/STATUS_DISCOVERY_TIMEOUT - const.py) could grow it
    without bound.
    """
    connected_api.start_status_frame_capture(phase="opening")

    for _ in range(api_module.MAX_STATUS_DISCOVERY_FRAMES + 50):
        connected_api._handle_message("ss" + "10" + "FEDCBA" + CMD_UP + "00000000")

    assert connected_api._status_discovery_frames is not None
    assert len(connected_api._status_discovery_frames) == (
        api_module.MAX_STATUS_DISCOVERY_FRAMES
    )


# ---------------------------------------------------------------------------
# start_status_frame_capture(): claiming the one hub-wide capture buffer.
# A fresh, still-open capture must keep blocking a second claimant (not be
# stolen), but a capture whose owning flow never finished it (closed,
# navigated away from, or otherwise abandoned between claiming the buffer
# and its own next await) must stop blocking everyone forever once it is
# older than STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS - see that
# constant's own comment in const.py for why, and
# CalibrationFlowHandler._claim_or_advance_capture() (options_flow_
# calibration.py, exercised in tests/test_options_flow_calibration.py) for
# the caller that waits out exactly this busy-vs-stale distinction instead
# of surfacing an immediate dead-end error.
# ---------------------------------------------------------------------------


async def test_start_status_frame_capture_raises_while_another_capture_is_fresh(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Unchanged behavior for the common case: a capture opened moments
    ago by a different operation must still block a second claimant
    rather than being stolen - see _start_calibration_capture()'s own
    docstring (options_flow_calibration.py) for why callers must not
    force their way in on this RuntimeError.
    """
    connected_api.start_status_frame_capture(phase="discovery")

    with pytest.raises(RuntimeError, match="already active"):
        connected_api.start_status_frame_capture(phase="opening")

    # Untouched - not stolen.
    assert connected_api._status_discovery_phase == "discovery"
    assert connected_api._status_discovery_frames == []


async def test_start_status_frame_capture_treats_unparsable_started_at_as_busy(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Defensive fallback: start_status_frame_capture() always sets
    _status_discovery_started_at together with _status_discovery_frames,
    so this should not happen in practice - but nothing enforces that
    invariant for whatever sets these two attributes, and if a capture's
    age can't be determined at all (started_at missing or unparsable),
    treating it as busy is the only safe default. Silently reclaiming a
    capture of truly unknown age would be the same data-corrupting steal
    this whole mechanism exists to prevent.
    """
    connected_api.start_status_frame_capture(phase="discovery")
    connected_api._status_discovery_started_at = None

    with pytest.raises(RuntimeError, match="already active"):
        connected_api.start_status_frame_capture(phase="opening")

    assert connected_api._status_discovery_phase == "discovery"


async def test_start_status_frame_capture_reclaims_a_stale_capture(
    connected_api: SchellenbergUsbApi,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The actual fix: once the open capture is older than
    STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS, a new claimant must
    succeed - discarding the abandoned capture and starting its own,
    with a warning logged - rather than being blocked by it forever.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.schellenberg_usb.api")
    connected_api.start_status_frame_capture(phase="discovery")
    connected_api._status_discovery_started_at = (
        dt_util.now()
        - timedelta(seconds=STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS + 1)
    ).isoformat()

    connected_api.start_status_frame_capture(phase="opening")

    assert connected_api._status_discovery_phase == "opening"
    assert connected_api._status_discovery_frames == []
    assert any("stale" in record.message.lower() for record in caplog.records)


async def test_start_status_frame_capture_never_reclaims_a_still_calibrating_capture(
    connected_api: SchellenbergUsbApi,
) -> None:
    """**Fixed:** STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS used to be a
    bare 120s, well under CALIBRATION_TIMEOUT (300s) - and a single
    calibration leg awaits movement-start and then stop sequentially,
    each up to CALIBRATION_TIMEOUT on its own, so a genuinely still-
    running leg could legitimately keep this capture open past 120s long
    before it could honestly be called abandoned. A second flow's claim
    at that point used to succeed, silently corrupting the first flow's
    capture. Simulates a capture just past the old 120s value - still
    well within one real wait - and asserts it is correctly refused, not
    reclaimed, as busy.
    """
    connected_api.start_status_frame_capture(phase="opening")
    connected_api._status_discovery_started_at = (
        dt_util.now() - timedelta(seconds=150)
    ).isoformat()

    with pytest.raises(RuntimeError, match="already active"):
        connected_api.start_status_frame_capture(phase="closing")

    # Untouched - not stolen.
    assert connected_api._status_discovery_phase == "opening"


async def test_handle_message_rftu_resolves_verify_future_and_records_mode(
    connected_api: SchellenbergUsbApi,
) -> None:
    """The device-verification handshake's own reply line. connect()'s own
    tests above mock verify_device() itself rather than feeding it this
    wire-level reply, so this parsing had no coverage anywhere.
    """
    connected_api._verify_future = connected_api.hass.loop.create_future()

    connected_api._handle_message("RFTU_V20 F:20180510_DFBD B:1")

    assert connected_api._device_version == "RFTU_V20"
    assert connected_api._device_mode == "initial"  # B:1
    assert connected_api._verify_future.done()
    assert connected_api._verify_future.result() is True


async def test_pop_fresh_calibration_position_returns_it_once_then_none(
    connected_api: SchellenbergUsbApi,
) -> None:
    """One-shot handoff from a fresh "Pair and calibrate" run to the
    brand-new cover entity it creates (see cover.py's async_added_to_hass):
    popping must consume the value, so a later restart - which calls this
    again with nothing left to give - falls through to the entity's normal
    restored-state/CONF_INITIAL_POSITION priority instead of reusing it.
    """
    connected_api.set_fresh_calibration_position("BLIND1", 100)

    assert connected_api.pop_fresh_calibration_position("BLIND1") == 100
    assert connected_api.pop_fresh_calibration_position("BLIND1") is None


async def test_pop_fresh_calibration_position_without_a_prior_set_is_none(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A blind_id nothing was ever set for pops to None, not a KeyError."""
    assert connected_api.pop_fresh_calibration_position("NEVER_SET") is None


# ---------------------------------------------------------------------------
# _record_last_received_message() (via _handle_message()'s own "ss" branch):
# validation and the cap on _last_received_messages.
# Previously this cache had neither: any raw, merely-uppercased device_id/
# enum substring became a permanent key, regardless of whether it was ever
# real hex.
# ---------------------------------------------------------------------------


def test_handle_message_does_not_cache_an_ss_frame_with_a_non_hex_device_id(
    connected_api: SchellenbergUsbApi,
) -> None:
    """A corrupted frame (RF noise, a brownout, ...) whose device_id
    substring isn't real hex must never mint a cache entry - unlike the
    raw, merely-uppercased identity _handle_message() itself still uses for
    registration lookup and signal dispatch (both already no-op harmlessly
    for a bogus key, since nothing real is ever registered under one).
    """
    connected_api._handle_message("ss10ZZZZZZ0100000000")

    assert connected_api._last_received_messages == {}


def test_handle_message_evicts_the_oldest_identity_once_the_cache_is_full(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Before this fix, _last_received_messages had no cap at all, so a
    noisy RF environment producing many distinct, syntactically-valid
    identities this hub will never register an entity for - not corrupted
    garbage, which the test above covers - could still accumulate forever.
    """
    for index in range(api_module.MAX_LAST_RECEIVED_MESSAGES + 1):
        device_id = f"{index:06X}"
        connected_api._handle_message(f"ss10{device_id}0100000000")

    assert len(connected_api._last_received_messages) == (
        api_module.MAX_LAST_RECEIVED_MESSAGES
    )
    first_seen = ("000000", "10")
    last_seen = (f"{api_module.MAX_LAST_RECEIVED_MESSAGES:06X}", "10")
    assert first_seen not in connected_api._last_received_messages
    assert last_seen in connected_api._last_received_messages


def test_handle_message_moves_a_re_seen_identity_back_to_the_front_of_the_cache(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Eviction order is recency of last update, not first-ever-seen order:
    re-seeing "000000" after it was already cached must protect it from
    eviction exactly as if it were new, rather than leaving it stuck at the
    front of the queue under its original, now-stale insertion position.
    """
    connected_api._handle_message(f"ss10{'000000'}0100000000")
    for index in range(1, api_module.MAX_LAST_RECEIVED_MESSAGES):
        device_id = f"{index:06X}"
        connected_api._handle_message(f"ss10{device_id}0100000000")
    # Cache is now exactly full (MAX_LAST_RECEIVED_MESSAGES entries: "000000"
    # plus indices 1..MAX_LAST_RECEIVED_MESSAGES-1). Re-seeing "000000" here
    # must not grow it further, and must mark "000000" as freshly used.
    connected_api._handle_message(f"ss10{'000000'}0100000000")

    # One more, brand-new identity now has to evict *something*.
    overflow_device_id = f"{api_module.MAX_LAST_RECEIVED_MESSAGES:06X}"
    connected_api._handle_message(f"ss10{overflow_device_id}0100000000")

    assert len(connected_api._last_received_messages) == (
        api_module.MAX_LAST_RECEIVED_MESSAGES
    )
    # "000000" survives (recently re-seen); "000001" - the next-oldest,
    # never re-seen - is the one actually evicted instead.
    assert ("000000", "10") in connected_api._last_received_messages
    assert ("000001", "10") not in connected_api._last_received_messages


# ---------------------------------------------------------------------------
# get_last_received_for_identities()/get_last_secondary_frame(): previously
# exercised only through MagicMock stand-ins in
# tests/test_pairing_subentry_flow.py, never against a real
# SchellenbergUsbApi with real frame data - including the "pick the newest
# of several matching identities" branch, which no test anywhere reached.
# ---------------------------------------------------------------------------


def test_get_last_received_for_identities_returns_the_newest_matching_frame(
    connected_api: SchellenbergUsbApi,
) -> None:
    """Of several identities supplied at once, the one with the highest
    recorded sequence number wins, regardless of dict insertion order.
    """
    connected_api._last_received_messages[("ABCDEF", "10")] = {
        "device_id": "ABCDEF",
        "enum": "10",
        "command": "01",
        "sequence": 5,
    }
    connected_api._last_received_messages[("ABCDEF", "20")] = {
        "device_id": "ABCDEF",
        "enum": "20",
        "command": "02",
        "sequence": 7,
    }

    result = connected_api.get_last_received_for_identities(
        (("ABCDEF", "10"), ("ABCDEF", "20"))
    )

    assert result is not None
    assert result["enum"] == "20"
    assert result["sequence"] == 7


def test_get_last_received_for_identities_returns_none_without_a_match(
    connected_api: SchellenbergUsbApi,
) -> None:
    """No frame recorded for any supplied identity - not even an empty dict,
    which int(message["sequence"]) would otherwise crash comparing against.
    """
    connected_api._last_received_messages[("ABCDEF", "10")] = {
        "device_id": "ABCDEF",
        "enum": "10",
        "command": "01",
        "sequence": 1,
    }

    assert connected_api.get_last_received_for_identities((("FEDCBA", "99"),)) is None
    assert connected_api.get_last_received_for_identities(()) is None


def test_get_last_secondary_frame_delegates_to_get_last_received_for_identities(
    connected_api: SchellenbergUsbApi,
) -> None:
    """get_last_secondary_frame() is a thin wrapper (see its own docstring) -
    this is the regression test for that delegation itself, not just the
    lookup logic it delegates to (covered directly above).
    """
    connected_api._last_received_messages[("ABCDEF", "30")] = {
        "device_id": "ABCDEF",
        "enum": "30",
        "command": "00",
        "sequence": 1,
    }

    assert connected_api.get_last_secondary_frame(
        (("ABCDEF", "30"),)
    ) == connected_api.get_last_received_for_identities((("ABCDEF", "30"),))


# ---------------------------------------------------------------------------
# SchellenbergProtocol.data_received(): the raw serial receive buffer -
# previously completely untested; every other test in this file exercises
# message handling through SchellenbergUsbApi._handle_message() directly
# (via FakeTransport, bypassing the asyncio.Protocol layer entirely), never
# through the actual newline-splitting/buffering this class does on raw
# bytes. Each test constructs SchellenbergProtocol directly - no hass or
# connected_api fixture needed, since data_received() never touches
# self.api, only connection_lost() does.
# ---------------------------------------------------------------------------


def test_data_received_parses_a_message_split_across_two_chunks() -> None:
    received: list[str] = []
    protocol = api_module.SchellenbergProtocol(received.append, api=Mock())

    protocol.data_received(b"ss10ABCDE")
    assert received == []  # no terminator yet - nothing dispatched
    protocol.data_received(b"F0000010000\n")

    assert received == ["ss10ABCDEF0000010000"]
    assert protocol.buffer == ""


def test_data_received_parses_multiple_messages_in_one_chunk() -> None:
    received: list[str] = []
    protocol = api_module.SchellenbergProtocol(received.append, api=Mock())

    protocol.data_received(b"t1\nt0\n")

    assert received == ["t1", "t0"]


def test_data_received_keeps_buffering_a_partial_line_under_the_cap() -> None:
    """An ordinary, merely-not-yet-terminated line must not be discarded
    just for being the only thing data_received() has seen so far - only
    genuinely runaway growth (tested below) should ever reset the buffer.
    """
    protocol = api_module.SchellenbergProtocol(Mock(), api=Mock())

    protocol.data_received(b"ss10ABCDEF0000")

    assert protocol.buffer == "ss10ABCDEF0000"


def test_data_received_resets_the_buffer_once_it_exceeds_the_cap_without_a_terminator(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: a flaky connection, a firmware
    glitch, a brownout, or a misconfigured port that stops producing a
    clean "\\n" terminator used to grow this buffer without limit for as
    long as that lasted, re-copying the whole (ever-larger) string on every
    single chunk along the way. MAX_SERIAL_BUFFER_LENGTH (api.py) is
    nowhere near any real message - the longest one actually parsed is a
    few dozen bytes - so this never fires during normal operation.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.schellenberg_usb.api")
    received: list[str] = []
    protocol = api_module.SchellenbergProtocol(received.append, api=Mock())

    garbage = "X" * (api_module.MAX_SERIAL_BUFFER_LENGTH + 1)
    protocol.data_received(garbage.encode("ascii"))

    assert protocol.buffer == ""
    assert received == []  # never a valid line - nothing to dispatch
    warning_records = [
        record for record in caplog.records if "buffer exceeded" in record.message
    ]
    assert len(warning_records) == 1
    assert warning_records[0].levelno == logging.WARNING


def test_data_received_cap_is_measured_after_draining_complete_lines() -> None:
    """A chunk that both completes a backlog of real lines *and* leaves a
    new, still-partial tail under the cap must keep that tail rather than
    discarding it - the cap only ever judges what is left after every
    complete line already found has been drained and dispatched.
    """
    received: list[str] = []
    protocol = api_module.SchellenbergProtocol(received.append, api=Mock())

    protocol.data_received(b"t1\nt0\nss10ABCDEF0000")

    assert received == ["t1", "t0"]
    assert protocol.buffer == "ss10ABCDEF0000"
