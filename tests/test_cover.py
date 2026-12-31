"""Tests for the cover entity's command dispatch and stop-at-target logic.

SchellenbergCover instances here are built directly (not through
async_setup_entry) with a MagicMock api, since these tests are only about
the entity's own decision logic: which commands it sends and when.
async_write_ha_state() is stubbed out because these tests assert on command
dispatch, not on the entity's reported state, and a bare entity built this
way was never handed a real entity platform to write state through.

The final section (test_async_setup_entry_...) is one exception: it drives
the real async_setup_entry() against a MockConfigEntry/ConfigSubentry pair,
because that function's own job - turning a saved blind subentry into a
device-registry device plus one SchellenbergCover, and migrating a
pre-stable-ID entity's unique_id when it finds one - cannot be exercised by
building the entity directly.

test_real_incoming_frame_reaches_a_real_cover_through_the_dispatcher is the
other: every dispatcher test elsewhere in this file hand-synthesizes the
signal it asserts on (async_dispatcher_send(hass, f"{SIGNAL_DEVICE_EVENT}_
...", ...), called directly by the test), which proves the cover reacts
correctly to that signal but never actually runs api.py's own frame-
decoding code that is supposed to produce it. That one test instead builds
its cover with a real SchellenbergUsbApi (connected_api, backed by a
FakeTransport - see conftest.py) and feeds a real, hardware-captured raw
frame into its _handle_message(), to exercise the real send-to-receive
dispatcher contract between the two modules at least once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from types import MappingProxyType
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, Mock

import pytest
from homeassistant.components.cover import ATTR_CURRENT_POSITION, ATTR_POSITION
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schellenberg_usb.api import SchellenbergUsbApi, StopOutcome
from custom_components.schellenberg_usb.const import (
    AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS,
    CMD_DOWN,
    CMD_UP,
    CONF_CLOSE_TIME,
    CONF_DEVICE_ENUM,
    CONF_DEVICE_ID,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_ENUM,
    CONF_GROUP_MEMBERS,
    CONF_GROUP_NAME,
    CONF_INITIAL_POSITION,
    CONF_LAST_CONFIRMED_POSITION,
    CONF_MOVE_RESEND_DELAY,
    CONF_MOVE_RESENDS,
    CONF_OPEN_TIME,
    CONF_SERIAL_PORT,
    CONF_STATUS_DEVICE_ID,
    CONF_STATUS_ENUM,
    CONF_STATUS_IDENTITY_SOURCE,
    CONF_STOP_RESEND_DELAY,
    CONF_STOP_RESENDS,
    DOMAIN,
    EVENT_STARTED_MOVING_DOWN,
    EVENT_STARTED_MOVING_UP,
    EVENT_STOPPED,
    MOVE_COMMAND_EXTRA_RESENDS,
    MOVE_COMMAND_RESEND_DELAY_SECONDS,
    POSITION_UPDATE_LOOP_TIMEOUT_SECONDS,
    SIGNAL_DEVICE_EVENT,
    SIGNAL_MOTOR_POSITION,
    STATUS_IDENTITY_SOURCE_UNKNOWN,
    STOP_COMMAND_EXTRA_RESENDS,
    STOP_COMMAND_LATENCY_SECONDS,
    STOP_COMMAND_RESEND_DELAY_SECONDS,
    SUBENTRY_TYPE_BLIND,
    SUBENTRY_TYPE_GROUP,
)
from custom_components.schellenberg_usb.cover import (
    SchellenbergCover,
    SchellenbergGroupCover,
    async_setup_entry,
)
from custom_components.schellenberg_usb.device_registry_compat import (
    async_get_device_by_identifier_compat,
)
from custom_components.schellenberg_usb.runtime_translation_text import (
    runtime_translation_text,
)
from tests.conftest import written
from tests.test_api import _run_until


class _FakeClock:
    """A controllable stand-in for time.monotonic().

    _update_position() and the position-tracking loop only ever care about
    *elapsed* time, so a fake clock that advances by an explicit amount each
    time the loop's own asyncio.sleep() is awaited reproduces real elapsed-
    time behavior deterministically and instantly, without any real
    waiting.
    """

    def __init__(self, start: float = 1_000.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def _build_cover(hass: HomeAssistant, api: Any, **overrides: Any) -> SchellenbergCover:
    kwargs: dict[str, Any] = {
        "api": api,
        "device_id": "ABCDEF",
        "device_enum": "10",
        "device_name": "Living Room Blind",
    }
    kwargs.update(overrides)
    cover = SchellenbergCover(**kwargs)
    cover.hass = hass
    cover.entity_id = "cover.living_room_blind"
    cover.async_write_ha_state = MagicMock()  # type: ignore[method-assign, misc]
    # A bare MagicMock's pop_fresh_calibration_position(...) would otherwise
    # return a truthy MagicMock instead of None, which async_added_to_hass()
    # would wrongly treat as a real fresh-calibration position. Default it
    # to "nothing to pop" - but only if a test hasn't already configured
    # its own return value (before *or* after calling this helper, since
    # api is the caller's own object either way): an untouched Mock's
    # .return_value is itself still an auto-generated MagicMock, which is
    # how this tells "never configured" apart from "deliberately set".
    if isinstance(api, MagicMock) and isinstance(
        api.pop_fresh_calibration_position.return_value, MagicMock
    ):
        api.pop_fresh_calibration_position.return_value = None
    # Same reasoning, same idiom, for the new contention-aware stop-lead
    # check in _async_position_update_loop(): a bare MagicMock's own
    # .move_lock_busy would otherwise auto-vivify as a (truthy) MagicMock
    # attribute, silently doubling the latency-compensation lead for
    # every existing position-loop test that never heard of contention.
    # Defaulted to "not busy" here, but only if a test hasn't already set
    # its own value (before *or* after calling this helper).
    if isinstance(api, MagicMock) and isinstance(api.move_lock_busy, MagicMock):
        api.move_lock_busy = False
    # control_blind_stop()'s own acked_at_out needs no default here: a
    # bare AsyncMock(return_value=...) never touches the list a caller
    # passes in, so it stays empty by itself.
    return cover


async def test_async_open_cover_sends_up_via_control_blind_with_retry(
    hass: HomeAssistant,
) -> None:
    """Open goes through control_blind_with_retry(), not a bare control_blind().

    Regression guard for several blinds commanded close together silently
    losing all but one command to the stick's own single-RF-transmitter
    busy state: async_open_cover() used to await wait_for_transmitter_idle()
    and then call control_blind() directly, each blind checking that same
    shared "idle" event independently - see async_open_cover()'s own
    comment for the full story of why that raced. control_blind_with_retry()
    (api.py) now does the waiting *and* the busy-retry itself, serialized
    hub-wide through its own lock - covered end-to-end at the api.py level
    (test_control_blind_with_retry_serializes_two_blinds_instead_of_racing
    and friends in test_api.py); this only has to confirm cover.py actually
    calls it, with the right arguments.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_open_cover()

    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_UP,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_async_close_cover_sends_down_via_control_blind_with_retry(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_open_cover_sends_up_via_control_blind_with_retry."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_close_cover()

    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_DOWN,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_init_defaults_resend_counts_to_the_global_constants(
    hass: HomeAssistant,
) -> None:
    """A blind with no CONF_MOVE_RESENDS/CONF_STOP_RESENDS of its own (every
    blind paired before this feature existed) must fall back to the global
    MOVE_COMMAND_EXTRA_RESENDS/STOP_COMMAND_EXTRA_RESENDS (const.py) -
    mirrors _travel_time_open's/_travel_time_close's own DEFAULT_TRAVEL_
    TIME_SECONDS fallback for the same reason, just above these two in
    __init__.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)

    assert cover._move_resends == MOVE_COMMAND_EXTRA_RESENDS
    assert cover._stop_resends == STOP_COMMAND_EXTRA_RESENDS


async def test_init_reads_per_blind_resend_overrides_from_subentry_data(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_init_defaults_resend_counts_to_the_global_constants
    above, for a blind that *has* set its own CONF_MOVE_RESENDS/CONF_STOP_
    RESENDS (config_flow.py's edit step) - these must override the global
    constants, independent of each other.
    """
    api = MagicMock()
    cover = _build_cover(
        hass, api, device_data={CONF_MOVE_RESENDS: 0, CONF_STOP_RESENDS: 5}
    )

    assert cover._move_resends == 0
    assert cover._stop_resends == 5


async def test_init_defaults_resend_delays_to_the_global_constants(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_init_defaults_resend_counts_to_the_global_constants
    above, for CONF_MOVE_RESEND_DELAY/CONF_STOP_RESEND_DELAY instead: a
    blind with neither of its own falls back to the global MOVE_COMMAND_
    RESEND_DELAY_SECONDS/STOP_COMMAND_RESEND_DELAY_SECONDS (const.py).
    """
    api = MagicMock()
    cover = _build_cover(hass, api)

    assert cover._move_resend_delay == MOVE_COMMAND_RESEND_DELAY_SECONDS
    assert cover._stop_resend_delay == STOP_COMMAND_RESEND_DELAY_SECONDS


async def test_init_reads_per_blind_resend_delay_overrides_from_subentry_data(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_init_reads_per_blind_resend_overrides_from_subentry_data
    above, for CONF_MOVE_RESEND_DELAY/CONF_STOP_RESEND_DELAY instead -
    these must override the global constants, independent of each other.
    """
    api = MagicMock()
    cover = _build_cover(
        hass,
        api,
        device_data={CONF_MOVE_RESEND_DELAY: 0.0, CONF_STOP_RESEND_DELAY: 1.5},
    )

    assert cover._move_resend_delay == 0.0
    assert cover._stop_resend_delay == 1.5


async def test_async_open_cover_cancels_a_pending_move_first(
    hass: HomeAssistant,
) -> None:
    """A new open must end a prior stop's own now-detached resend task.

    Regression guard, mirroring test_async_stop_cover_cancels_a_pending_
    move_for_this_device_first: control_blind_stop()'s own best-effort
    extra resends now run in a detached background task that can still
    be in flight after a stop has already returned (see that method's own
    docstring in api.py) - without this call, one of those resends could
    land after this new open has already started and silently re-stop it.
    """
    call_order: list[str] = []

    def _record_cancel(_device_id: str, _device_enum: str) -> None:
        call_order.append("cancel")

    async def _record_retry(*_args: object, **_kwargs: object) -> bool:
        call_order.append("open")
        return True

    api = MagicMock()
    api.cancel_pending_move = Mock(side_effect=_record_cancel)
    api.control_blind_with_retry = AsyncMock(side_effect=_record_retry)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_open_cover()

    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )
    assert call_order == ["cancel", "open"]


async def test_async_close_cover_cancels_a_pending_move_first(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_open_cover_cancels_a_pending_move_first."""
    call_order: list[str] = []

    def _record_cancel(_device_id: str, _device_enum: str) -> None:
        call_order.append("cancel")

    async def _record_retry(*_args: object, **_kwargs: object) -> bool:
        call_order.append("close")
        return True

    api = MagicMock()
    api.cancel_pending_move = Mock(side_effect=_record_cancel)
    api.control_blind_with_retry = AsyncMock(side_effect=_record_retry)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_close_cover()

    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )
    assert call_order == ["cancel", "close"]


async def test_async_open_cover_sets_the_last_confirmed_direction(
    hass: HomeAssistant,
) -> None:
    """Seeds _last_confirmed_direction (see its own comment in __init__) so
    a later secondary-identity guess has a real direction to toggle from -
    and clears any guess a previous, never-confirmed session left behind,
    the same as _handle_event()'s own STARTED_MOVING branch does for a
    primary identity's echo.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._position_tracking_is_guessed = True

    await cover.async_open_cover()

    assert cover._last_confirmed_direction == "opening"
    assert cover._position_tracking_is_guessed is False


async def test_async_close_cover_sets_the_last_confirmed_direction(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_open_cover_sets_the_last_confirmed_direction."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._position_tracking_is_guessed = True

    await cover.async_close_cover()

    assert cover._last_confirmed_direction == "closing"
    assert cover._position_tracking_is_guessed is False


async def test_async_open_cover_raises_when_control_blind_with_retry_fails(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_stop_cover_raises_when_control_blind_stop_fails for open.

    Regression guard: a failed open used to leave _attr_is_opening stuck
    True, reporting a movement that never physically happened.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_open_cover()

    assert cover._attr_is_opening is False
    assert cover._move_start_time is None


async def test_async_close_cover_raises_when_control_blind_with_retry_fails(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_stop_cover_raises_when_control_blind_stop_fails for close.

    Regression guard: a failed close used to leave _attr_is_closing stuck
    True, reporting a movement that never physically happened.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()

    assert cover._attr_is_closing is False
    assert cover._move_start_time is None


async def test_async_open_cover_clears_stale_target_when_a_preserved_leg_fails(
    hass: HomeAssistant,
) -> None:
    """Regression guard: a failed, target-preserving leg must not leave
    a stale target behind.

    A failed set_cover_position() leg (_preserve_target=True) used to leave
    _target_position stale, since only a plain, non-preserving open/close
    cleared it on failure. A later, completely unrelated move - typically
    the blind's own physical remote control, picked up via _handle_event() -
    never touches _target_position either, so it could inherit that stale
    value and get auto-stopped by _async_position_update_loop() at a long-
    invalid position that has nothing to do with it.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._target_position = 40  # stale target a set_cover_position() leg set

    with pytest.raises(HomeAssistantError):
        await cover.async_open_cover(_preserve_target=True)

    assert cover._attr_is_opening is False
    assert cover._target_position is None


async def test_async_close_cover_clears_stale_target_when_a_preserved_leg_fails(
    hass: HomeAssistant,
) -> None:
    """Mirrors the open-side regression guard above for close."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._target_position = 40

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover(_preserve_target=True)

    assert cover._attr_is_closing is False
    assert cover._target_position is None


async def test_async_open_cover_failure_does_not_clobber_anothers_live_target(
    hass: HomeAssistant,
) -> None:
    """A failing *plain* open must not wipe a different leg's live target.

    The two regression tests above cover a *preserved* leg's own target
    being cleared on its own failure (_preserve_target=True) - correct,
    since that leg owns the target it is being asked to preserve. The
    failure path used to clear self._target_position unconditionally
    though, regardless of *this* call's own _preserve_target - so a
    plain open (_preserve_target=False, which has no target concept of
    its own; any stale one of its own was already dropped at the top of
    this same method) could still wipe a target that arrived in the
    meantime and belongs to someone else entirely: self._target_position
    is shared, per-entity state, and this call's own two awaits (the
    cancel-tracking call, and this one) are real suspension points a
    different, genuinely live set_cover_position() leg's own first,
    synchronous write can land inside, same as the STARTED_MOVING/STOPPED
    tests elsewhere in this file already establish for other fields.
    Reproduced here without needing any precise interleaving: the
    control_blind_with_retry mock itself sets the other leg's target
    before failing, which is enough to show the failure path's own
    unconditional clear was the only thing that could still destroy it.
    """

    async def fake_retry_then_fail(*_args: object, **_kwargs: object) -> bool:
        # A different, genuinely live set_cover_position() leg's target
        # landing while this plain open's own write is in flight - then
        # this call's own write fails outright.
        cover._target_position = 40
        return False

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(side_effect=fake_retry_then_fail)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_open_cover()  # plain open - _preserve_target defaults False

    assert cover._target_position == 40


async def test_async_close_cover_failure_does_not_clobber_anothers_live_target(
    hass: HomeAssistant,
) -> None:
    """Mirrors the open-side regression guard above for close."""

    async def fake_retry_then_fail(*_args: object, **_kwargs: object) -> bool:
        cover._target_position = 60
        return False

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(side_effect=fake_retry_then_fail)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()  # plain close - _preserve_target defaults False

    assert cover._target_position == 60


async def test_async_open_cover_does_not_start_tracking_before_retry_succeeds(
    hass: HomeAssistant,
) -> None:
    """Regression guard for a short set_cover_position() leg queued behind
    other blinds racing past its own target before its command is even sent.

    control_blind_with_retry() serializes hub-wide through api.py's own
    _move_lock and does not return until its command is actually accepted
    - so a blind commanded while another one's own transmission is still
    in flight can sit waiting a while before its own command reaches the
    stick even once. If _move_start_time/_move_start_position and the
    tracking loop were already running during that wait (as they used to
    be - started optimistically before this same await, not after it),
    the elapsed-time estimate would count that queued wait as travel time
    too: for a short enough leg behind enough other blinds in the same
    burst, the estimate could reach the target - and the loop would act on
    that by firing its own stop - before this blind's own open/close
    command had been transmitted even once.

    Proven here by a control_blind_with_retry() stand-in that looks at the
    entity's own state *from inside the call*, before returning - exactly
    the moment a real call would instead still be waiting its turn on
    _move_lock.
    """
    observed: dict[str, Any] = {}
    # A plain local variable, not the reassigned cover._start_position_tracking
    # attribute itself: mypy keeps the latter typed as the real method's
    # Callable[[], None] signature inside fake_retry's own nested scope (the
    # ignore-comment below only covers the assignment statement itself, not
    # later reads of it from inside a closure), so reading .called through
    # it there specifically - unlike the plain, same-scope read after this
    # function's own await below - fails "has no attribute called". This
    # mock is what the attribute actually holds at runtime either way.
    mock_start_tracking = MagicMock()

    async def fake_retry(*_args: object, **_kwargs: object) -> bool:
        # Captured while this call is still "in flight" - standing in for
        # the real call still waiting for _move_lock, command not yet sent.
        observed["move_start_time_before"] = cover._move_start_time
        observed["move_start_position_before"] = cover._move_start_position
        observed["tracking_started_before"] = mock_start_tracking.called
        return True

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(side_effect=fake_retry)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = mock_start_tracking  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50

    await cover.async_open_cover()

    assert observed["move_start_time_before"] is None
    assert observed["move_start_position_before"] is None
    assert observed["tracking_started_before"] is False
    assert cover._move_start_time is not None
    assert cover._move_start_position == 50
    mock_start_tracking.assert_called_once_with()


async def test_async_close_cover_does_not_start_tracking_before_retry_succeeds(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_open_cover_does_not_start_tracking_before_retry_succeeds."""
    observed: dict[str, Any] = {}
    mock_start_tracking = MagicMock()

    async def fake_retry(*_args: object, **_kwargs: object) -> bool:
        observed["move_start_time_before"] = cover._move_start_time
        observed["move_start_position_before"] = cover._move_start_position
        observed["tracking_started_before"] = mock_start_tracking.called
        return True

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(side_effect=fake_retry)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = mock_start_tracking  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50

    await cover.async_close_cover()

    assert observed["move_start_time_before"] is None
    assert observed["move_start_position_before"] is None
    assert observed["tracking_started_before"] is False
    assert cover._move_start_time is not None
    assert cover._move_start_position == 50
    mock_start_tracking.assert_called_once_with()


async def test_async_open_cover_sets_move_start_time_to_plain_monotonic(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real _move_start_time must land at plain time.monotonic(), not
    pushed into the future.

    Companion to test_async_open_cover_does_not_start_tracking_before_
    retry_succeeds above, which only proves _move_start_time is set at
    all (not None) once control_blind_with_retry() succeeds. This proves
    *where* it is set to - pushing it into the future instead would
    freeze the reported position at the start of every move. See this
    assignment's own comment in _async_open_cover_body() for the full
    reasoning, and stop_lead_percent's own comment in
    _async_position_update_loop() for where that compensation lives
    instead.
    """
    clock = _FakeClock(2_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_open_cover()

    assert cover._move_start_time == 2_000.0


async def test_async_close_cover_sets_move_start_time_to_plain_monotonic(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_async_open_cover_sets_move_start_time_to_plain_monotonic."""
    clock = _FakeClock(2_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_close_cover()

    assert cover._move_start_time == 2_000.0


async def test_async_close_cover_skips_reset_for_redundant_resend(
    hass: HomeAssistant,
) -> None:
    """A redundant re-send of an already-in-progress close must not re-base
    the running position estimate.

    The README's own fine-position-control example scripts intentionally
    send open_cover/close_cover a second time, ~0.3s after the first,
    purely for RF reliability. If async_close_cover() cancelled position
    tracking unconditionally at call entry and only re-established it
    once *this* call's own control_blind_with_retry() succeeded - which
    can take well over a second queued behind another blind sharing the
    hub-wide _move_lock - the blind would keep moving under the first,
    already-accepted send the whole time while the HA-side estimate
    froze, then resumed from that stale, frozen value, permanently
    losing however far the blind actually travelled during the gap.
    Simulated here by marking the cover as already closing with a live
    tracking task and a valid baseline before calling async_close_cover()
    again, the way a real redundant re-send would find it.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73

    await cover.async_close_cover()

    cover._async_cancel_position_tracking.assert_not_awaited()
    cover._start_position_tracking.assert_not_called()
    assert cover._move_start_time == 1234.5
    assert cover._move_start_position == 73
    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_DOWN,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_async_open_cover_skips_reset_for_redundant_resend(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_close_cover_skips_reset_for_redundant_resend."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27

    await cover.async_open_cover()

    cover._async_cancel_position_tracking.assert_not_awaited()
    cover._start_position_tracking.assert_not_called()
    assert cover._move_start_time == 1234.5
    assert cover._move_start_position == 27
    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_UP,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_async_close_cover_redundant_resend_failure_keeps_move_alive(
    hass: HomeAssistant,
) -> None:
    """A redundant re-send's own failed transmission must not abort the
    still-genuinely-in-progress original move or raise to the caller.

    Unlike a genuinely new close's failed control_blind_with_retry() (see
    test_async_close_cover_raises_when_control_blind_with_retry_fails),
    the first send already succeeded here - that is what makes this
    second call a detected "redundant resend" in the first place - so the
    blind is still really closing. Reporting the whole call as failed
    would incorrectly flip is_closing to False and could abort a caller's
    script mid-sequence over a reliability re-send that was never
    required for correctness.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73

    await cover.async_close_cover()  # must not raise

    assert cover._attr_is_closing is True
    assert cover._move_start_time == 1234.5
    assert cover._move_start_position == 73
    cover._async_cancel_position_tracking.assert_not_awaited()


async def test_async_open_cover_redundant_resend_failure_keeps_move_alive(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_close_cover_redundant_resend_failure_keeps_move_alive."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27

    await cover.async_open_cover()  # must not raise

    assert cover._attr_is_opening is True
    assert cover._move_start_time == 1234.5
    assert cover._move_start_position == 27
    cover._async_cancel_position_tracking.assert_not_awaited()


async def test_has_live_tracking_in_direction_false_when_not_moving(
    hass: HomeAssistant,
) -> None:
    """A fresh/idle cover has no live tracking in either direction."""
    cover = _build_cover(hass, MagicMock())

    assert cover._has_live_tracking_in_direction(opening=True) is False
    assert cover._has_live_tracking_in_direction(opening=False) is False


async def test_has_live_tracking_in_direction_false_when_task_already_done(
    hass: HomeAssistant,
) -> None:
    """A finished tracking task (the move already ended) is not live tracking.

    Guards against treating a stale task reference - e.g. one that reached
    its own 0%/100% end stop and returned, but has not yet been cleared -
    as evidence of an in-progress move.
    """
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = True
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73

    assert cover._has_live_tracking_in_direction(opening=False) is False


async def test_has_live_tracking_in_direction_false_for_opposite_direction(
    hass: HomeAssistant,
) -> None:
    """Live tracking while opening must not count as live tracking for closing."""
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27

    assert cover._has_live_tracking_in_direction(opening=False) is False
    assert cover._has_live_tracking_in_direction(opening=True) is True


async def test_has_live_guessed_tracking_in_direction_false_when_not_moving(
    hass: HomeAssistant,
) -> None:
    """A fresh/idle cover has no live guessed tracking in either direction."""
    cover = _build_cover(hass, MagicMock())

    assert cover._has_live_guessed_tracking_in_direction(opening=True) is False
    assert cover._has_live_guessed_tracking_in_direction(opening=False) is False


async def test_has_live_guessed_tracking_in_direction_false_when_reliably_tracked(
    hass: HomeAssistant,
) -> None:
    """The mirror image of _has_live_tracking_in_direction(): this method
    must return False for exactly the state the other one returns True
    for, and vice versa - a reliably tracked (not guessed) move in this
    direction is not a live guess.
    """
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73
    cover._position_tracking_is_guessed = False

    assert cover._has_live_tracking_in_direction(opening=False) is True
    assert cover._has_live_guessed_tracking_in_direction(opening=False) is False


async def test_has_live_guessed_tracking_in_direction_false_for_opposite_direction(
    hass: HomeAssistant,
) -> None:
    """Live guessed tracking while opening must not count as live guessed
    tracking for closing.
    """
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27
    cover._position_tracking_is_guessed = True

    assert cover._has_live_guessed_tracking_in_direction(opening=False) is False
    assert cover._has_live_guessed_tracking_in_direction(opening=True) is True


async def test_has_live_guessed_tracking_in_direction_false_when_task_already_done(
    hass: HomeAssistant,
) -> None:
    """A finished tracking task is not live guessed tracking either."""
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = True
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73
    cover._position_tracking_is_guessed = True

    assert cover._has_live_guessed_tracking_in_direction(opening=False) is False


async def test_async_open_cover_redundant_resend_restarts_tracking_if_cleared(
    hass: HomeAssistant,
) -> None:
    """A redundant resend must re-check live tracking after its own await,
    not trust the snapshot taken before it.

    Regression guard for a real race: a genuine status frame for the
    original move (an auto-stop at target, or an external stop) can land
    and clear that move's own tracking via _handle_event() while *this*
    call's own control_blind_with_retry() is still in flight. By the time
    it returns, the is_redundant_resend snapshot taken at entry is stale -
    there is no longer a live original move for this call to piggyback
    on, so skipping re-tracking here would leave the blind moving under
    this call's own just-accepted command with nothing tracking it at
    all. Simulated by having control_blind_with_retry() itself clear the
    tracking state as a side effect, the way a real event handled mid-write
    would.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    async def clear_tracking_then_succeed(*_args: object, **_kwargs: object) -> bool:
        cover._position_update_task = None
        cover._attr_is_opening = False
        return True

    api.control_blind_with_retry = clear_tracking_then_succeed

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 40
    cover._move_start_time = 1234.5
    cover._move_start_position = 27

    await cover.async_open_cover()

    # The original move is gone; this call's own command must now be
    # (re)tracked as a fresh move rather than silently left untracked.
    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    cover._start_position_tracking.assert_called_once()
    assert cover._move_start_time != 1234.5
    assert cover._move_start_position == 40


async def test_async_close_cover_redundant_resend_raises_if_cleared_during_failed_await(
    hass: HomeAssistant,
) -> None:
    """Mirrors the restart-tracking regression above for the failure branch.

    If the original move's tracking is cleared mid-await (a real event
    handled while this call's own write was in flight) and this call's
    own transmission then fails too, there is no longer a genuinely
    in-progress original move to leave alone - the stale
    is_redundant_resend snapshot must not suppress ordinary failure
    handling, or a real failure would be silently swallowed.
    """
    api = MagicMock()
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    async def clear_tracking_then_fail(*_args: object, **_kwargs: object) -> bool:
        cover._position_update_task = None
        cover._attr_is_closing = False
        return False

    api.control_blind_with_retry = clear_tracking_then_fail

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()


async def test_async_open_cover_takes_over_a_live_guessed_session(
    hass: HomeAssistant,
) -> None:
    """Regression, found in review: _has_live_tracking_in_direction() used
    to read True for a still-unconfirmed _handle_secondary_activity() guess
    too (same is_opening/task-alive/baseline shape as a real move), so a
    real Home Assistant command arriving in the same direction as a live
    guess was wrongly treated as the redundant resend the two tests above
    exist for - skipping the exact block that confirms
    _last_confirmed_direction and clears _position_tracking_is_guessed.
    Worse, a set_cover_position() call lands with _preserve_target=True,
    arming self._target_position on that same still-guessed, still-"skipped"
    session - reaching the loop's explicit-target branch, which (unlike its
    two plain open/close-to-endstop siblings) has no guess guard of its own,
    and would persist the guess's own never-confirmed outcome as durable
    (see test_async_set_cover_position_takes_over_a_live_guessed_session
    below for that exact path). Fixed by excluding a guessed session from
    _has_live_tracking_in_direction() entirely, so a real command arriving
    now tears the guess down and starts a fresh, confirmed session instead
    of skipping the reset.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27
    cover._last_confirmed_direction = "closing"
    cover._position_tracking_is_guessed = True

    await cover.async_open_cover()

    cover._async_cancel_position_tracking.assert_awaited_once()
    cover._start_position_tracking.assert_called_once_with()
    assert cover._last_confirmed_direction == "opening"
    assert cover._position_tracking_is_guessed is False


async def test_async_close_cover_takes_over_a_live_guessed_session(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_async_open_cover_takes_over_a_live_guessed_session."""
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73
    cover._last_confirmed_direction = "opening"
    cover._position_tracking_is_guessed = True

    await cover.async_close_cover()

    cover._async_cancel_position_tracking.assert_awaited_once()
    cover._start_position_tracking.assert_called_once_with()
    assert cover._last_confirmed_direction == "closing"
    assert cover._position_tracking_is_guessed is False


async def test_async_set_cover_position_takes_over_a_live_guessed_session(
    hass: HomeAssistant,
) -> None:
    """End-to-end regression for the exact scenario review found: a
    set_cover_position() call (e.g. a dashboard slider) landing in the same
    direction as a live, still-unconfirmed secondary-identity guess - see
    test_async_open_cover_takes_over_a_live_guessed_session for the full
    mechanism this closes. Driven through async_set_cover_position() itself,
    rather than async_open_cover() directly, to prove the fix holds for the
    exact call path (_preserve_target=True) the bug was found against.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 40
    cover._attr_current_cover_position = 40
    cover._last_confirmed_direction = "closing"
    cover._position_tracking_is_guessed = True

    await cover.async_set_cover_position(**{ATTR_POSITION: 100})

    assert cover._target_position == 100
    cover._async_cancel_position_tracking.assert_awaited_once()
    assert cover._last_confirmed_direction == "opening"
    assert cover._position_tracking_is_guessed is False


async def test_async_open_cover_clears_guessed_flag_even_if_the_takeover_write_fails(
    hass: HomeAssistant,
) -> None:
    """Regression, found in a second review of the fix above: resetting
    _position_tracking_is_guessed only in the take-over block further down
    (reached only once the write below actually succeeds) left it stuck
    True whenever a live guess lost the race against a failed write -
    _async_cancel_position_tracking() tears the task down but never
    touches this flag itself, and with the task gone nothing was left to
    clear it afterwards either. Not a durable-write risk by itself -
    nothing here ever sets durable=True while it is still True - but a
    stale True could later make an unrelated, genuine EVENT_STOPPED
    discard a known position to unknown for no reason (see
    _handle_event()'s own guard on this same flag). Fixed by resetting it
    unconditionally right alongside the unconditional
    _async_cancel_position_tracking() call, before the write is even
    attempted, rather than only in the take-over block.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27
    cover._position_tracking_is_guessed = True

    with pytest.raises(HomeAssistantError):
        await cover.async_open_cover()

    assert cover._position_tracking_is_guessed is False


async def test_async_close_cover_clears_guessed_flag_even_if_the_takeover_write_fails(
    hass: HomeAssistant,
) -> None:
    """Mirrors
    test_async_open_cover_clears_guessed_flag_even_if_the_takeover_write_fails.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73
    cover._position_tracking_is_guessed = True

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()

    assert cover._position_tracking_is_guessed is False


async def test_async_open_cover_consumes_pending_flag_when_the_takeover_write_fails(
    hass: HomeAssistant,
) -> None:
    """Regression (W1, the 6th leak site, found in review): a reversal
    that tears down a previous move's own tracking above - see
    test_async_open_cover_clears_guessed_flag_even_if_the_takeover_write_
    fails above for the identical _position_tracking_is_guessed gap - but
    then never actually sends must not leave that previous move's own
    self._move_start_report_pending stuck True. Corrected in review: a
    later stop pressed on the now-settled cover would not itself show the
    stale start (async_stop_cover() also requires self._move_start_time is
    not None - see its own docstring, W1 - which this failure branch
    already clears), but a later, genuinely unrelated DEVICE-confirmed
    report (a stray STOPPED echo, a delayed "sl" frame) reads the flag
    directly, not was_opening_before_stop/was_closing_before_stop, and
    would still wrongly show the aborted reversal's own, by-then-stale
    previous move start instead of falling back to live.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_closing = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 73
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True

    with pytest.raises(HomeAssistantError):
        await cover.async_open_cover()

    assert cover._move_start_report_pending is False


async def test_async_close_cover_consumes_pending_flag_when_the_takeover_write_fails(
    hass: HomeAssistant,
) -> None:
    """Mirrors
    test_async_open_cover_consumes_pending_flag_when_the_takeover_write_fails.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._attr_is_opening = True
    cover._move_start_time = 1234.5
    cover._move_start_position = 27
    cover._last_known_move_start_position = 0
    cover._move_start_report_pending = True

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()

    assert cover._move_start_report_pending is False


async def test_set_cover_position_keeps_a_newer_targets_own_target(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> None:
    """Regression (N1, found in review): a second set_cover_position()
    call's own target must survive even though the first call's own
    open command gets cancelled - by the second call's own
    cancel_pending_move(), run unconditionally at its own entry (K1) -
    before it ever reaches the stick.

    Previously, the first call's own failure branch (reached once K1
    made control_blind_with_retry() raise MoveCancelled for it) treated
    that cancellation exactly like a genuine send failure: since it was
    called with _preserve_target=True, it unconditionally cleared
    self._target_position - which by then already belonged to the
    second, still-live call - so the second call went on to send its
    open command with no target at all and ran all the way to the
    physical 100% endstop instead of stopping at 60%. Uses the real
    connected_api, not a MagicMock, so the actual shared _move_lock and
    cancel_pending_move()/_move_cancel_requested bookkeeping are
    exercised rather than a mocked control_blind_with_retry() that could
    never reproduce this race in the first place.
    """
    cover = _build_cover(hass, connected_api, device_id="AAAAAA", device_enum="10")
    cover._attr_current_cover_position = 20
    # Stands in for another blind's own move/stop still occupying the
    # lock - both set_cover_position() calls below must genuinely queue.
    await connected_api._move_lock.acquire()

    task_first = asyncio.ensure_future(
        cover.async_set_cover_position(**{ATTR_POSITION: 60})
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task_first.done()
    assert written(connected_api) == []
    assert cover._target_position == 60

    # A second, different target arrives for the same cover while the
    # first call is still only queued for the lock - the reproduction
    # from review (N1): a slider moved twice in quick succession.
    task_second = asyncio.ensure_future(
        cover.async_set_cover_position(**{ATTR_POSITION: 80})
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert cover._target_position == 80

    connected_api._move_lock.release()
    await asyncio.wait_for(task_first, timeout=1)

    # The first call's own write was cancelled before it ever reached
    # the stick and raised nothing - its own target-clearing failure
    # branch must never have run at all.
    assert cover._target_position == 80

    for _ in range(5):
        await asyncio.sleep(0)
    # Exactly one write reached the stick (the second call's own open) -
    # the first call's own cancellation never sent anything of its own.
    assert len(written(connected_api)) == 1
    connected_api._handle_message("t1")
    await asyncio.wait_for(task_second, timeout=1)
    assert cover._target_position == 80


async def test_async_open_cover_does_not_raise_after_a_stop_won_the_lock_race(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> None:
    """Regression (N1/N3/N7, found in review), for the individual-cover
    entry point - mirrors test_group_cover_open_does_not_send_after_a_
    stop_won_the_lock_race above, which covers the identical fix for
    SchellenbergGroupCover.

    No HomeAssistantError expected, and self._attr_is_opening/_attr_
    current_cover_position left untouched: control_blind_with_retry()
    raises MoveCancelled for exactly this case (a newer call's own
    cancel_pending_move(), or a stop, landing while this call is still
    only queued for the lock), and this class's own async_open_cover()
    now catches it and returns quietly rather than reusing its genuine-
    failure handling (which would otherwise clear the optimistic
    direction/position state this call itself just set up) for an abort
    nothing about this call itself caused. Uses the real connected_api,
    not a MagicMock, so the actual shared _move_lock is exercised rather
    than a mocked control_blind_with_retry() that could never reproduce
    this race in the first place.
    """
    cover = _build_cover(hass, connected_api, device_id="AAAAAA", device_enum="10")
    cover._attr_current_cover_position = 20
    # Stands in for another blind's own move/stop still occupying the
    # lock - this cover's own acquire() below must genuinely queue.
    await connected_api._move_lock.acquire()

    task = asyncio.ensure_future(cover.async_open_cover())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []

    # Registers this exact identity's own cancellation - what a stop's
    # own control_blind_stop()/cancel_pending_move() would do - while
    # this call is still only queued for the lock.
    connected_api.cancel_pending_move("AAAAAA", "10")

    # The lock becomes free, as it would the instant that stop's own call
    # released it, with nobody else left queued ahead of this cover.
    connected_api._move_lock.release()

    await asyncio.wait_for(task, timeout=1)
    assert written(connected_api) == []


async def test_async_stop_cover_shows_live_position_for_a_reversal_still_queued(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (A1/N4, found in review): a stop landing on a direction
    reversal that is still only queued for the lock - its own write has
    not gone out yet - must show the live position, not the PREVIOUS,
    still-genuinely-running move's own stale start now mislabeled under
    the new direction.

    Before this fix, async_stop_cover()'s own distinguishing condition
    (self._move_start_time is not None - see W1's own fix) was falsely
    satisfied here too: the queued close call's own optimistic
    self._attr_is_closing = True ran immediately, long before its own
    write, but self._move_start_time still belonged to the earlier,
    still-live opening move - so a stop landing here showed that
    opening move's own start, now mislabeled as a closing move's start,
    instead of the live position. Fixed in _async_open_cover_body()/
    _async_close_cover_body() (see their own docstrings): a genuinely
    new move now snapshots the live position and clears self._move_
    start_time/_move_start_position before flipping the direction
    flags, so this condition correctly reads the reversal as not yet
    started. Uses the real connected_api (not a MagicMock) so the
    actual shared _move_lock queues the reversal for real, exactly as
    review's own reproduction required.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    cover = _build_cover(
        hass,
        connected_api,
        device_id="AAAAAA",
        device_enum="10",
        device_data={CONF_OPEN_TIME: 20.0, CONF_CLOSE_TIME: 20.0},
    )
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20
    cover._last_known_move_start_position = 20

    clock.advance(3.6)  # 18% of the 20s open travel time: 20 + 18 -> 38
    # Stands in for another blind's own move/stop still occupying the
    # lock - the reversal below must genuinely queue rather than send.
    await connected_api._move_lock.acquire()

    task = asyncio.ensure_future(cover.async_close_cover())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []
    # The reversal's own early setup already ran while only queued: the
    # live position was snapshotted and the previous move's own start
    # fields cleared before self._attr_is_closing flipped to True.
    assert cover._attr_is_closing is True
    assert cover._attr_current_cover_position == 38
    assert cover._move_start_time is None

    # The stop is started while the lock is still held externally too, so
    # it registers as a genuine _PriorityLock priority waiter alongside
    # the close call's own ordinary one - exactly like a real stop
    # pressed while a reversal is still only queued (K1's own mechanism,
    # which this test relies on to serve the stop first).
    stop_task = asyncio.ensure_future(cover.async_stop_cover())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not stop_task.done()
    connected_api._move_lock.release()
    await _run_until(lambda: len(written(connected_api)) == 1)
    connected_api._handle_message("t1")  # the stop is accepted
    await asyncio.wait_for(stop_task, timeout=1)

    assert cover._attr_current_cover_position == 38

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_async_stop_cover_sends_stop_via_control_blind_stop(
    hass: HomeAssistant,
) -> None:
    """Stop itself is sent via control_blind_stop(), not the plain control_blind().

    async_stop_cover() used to call control_blind() directly for its
    initiating stop, same as open/close - it was only the two automatic
    follow-up stop frames sent after it that used to bypass the transmit
    lock via send_priority_stop(). Confirmed real-hardware testing showed one
    of those follow-ups could still collide with an in-flight open/close
    command's own busy-retry, fighting over the stick's one RF transmitter.
    Those follow-ups (and send_priority_stop() itself) are long gone; the
    direct control_blind() call that replaced them has since been replaced
    in turn by control_blind_stop(), which briefly serializes against
    exactly that kind of collision instead of merely accepting it - see its
    own docstring and test_api.py's tests for control_blind_stop() itself.
    control_blind() must not be called from here any more at all.
    """
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)

    await cover.async_stop_cover()

    api.control_blind_stop.assert_awaited_once_with(
        cover._command_enum,
        device_id=cover._command_device_id,
        acked_at_out=ANY,
        stop_resends=cover._stop_resends,
        stop_resend_delay=cover._stop_resend_delay,
    )
    api.control_blind.assert_not_awaited()


async def test_async_stop_cover_cancels_a_pending_move_for_this_device_first(
    hass: HomeAssistant,
) -> None:
    """A stop must end this same blind's own move-retry loop before it sends.

    Regression guard for the exact collision described above and in
    async_stop_cover()'s own docstring: cancel_pending_move() has to run
    before control_blind_stop()'s write, not after, or a retry already
    queued by control_blind_with_retry() for this blind could resend
    open/close once this stop has already gone out.
    """
    call_order: list[str] = []

    def _record_cancel(_device_id: str, _device_enum: str) -> None:
        call_order.append("cancel")

    async def _record_stop(*_args: object, **_kwargs: object) -> StopOutcome:
        call_order.append("stop")
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.cancel_pending_move = Mock(side_effect=_record_cancel)
    api.control_blind_stop = AsyncMock(side_effect=_record_stop)
    cover = _build_cover(hass, api)

    await cover.async_stop_cover()

    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )
    assert call_order == ["cancel", "stop"]


async def test_async_stop_cover_does_not_itself_wait_for_transmitter_idle(
    hass: HomeAssistant,
) -> None:
    """async_stop_cover() leaves any idle-waiting entirely to control_blind_stop().

    control_blind_stop() does now wait for the transmitter to go idle in
    some cases (see its own docstring and test_api.py) - but that happens
    inside api.py, behind one call. This guards against async_stop_cover()
    itself ever also calling api.wait_for_transmitter_idle() directly, the
    way the old async_open_cover()/async_close_cover() pattern did before
    control_blind_with_retry() absorbed it for them: that would double the
    wait rather than close any gap, since control_blind_stop() already
    does it. api.wait_for_transmitter_idle is still configured (rather
    than left as a bare, non-awaitable MagicMock attribute) so this would
    fail loudly with a TypeError, not silently pass, if it ever were
    awaited from here.
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    api.wait_for_transmitter_idle = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)

    await cover.async_stop_cover()

    api.wait_for_transmitter_idle.assert_not_awaited()


async def test_async_stop_cover_raises_when_control_blind_stop_fails(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.FAILED)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)

    with pytest.raises(HomeAssistantError):
        await cover.async_stop_cover()


async def test_async_stop_cover_leaves_moving_state_untouched_when_stop_fails(
    hass: HomeAssistant,
) -> None:
    """Regression: a failed stop used to leave a moving cover's position frozen.

    async_stop_cover() now defers freezing the position and cancelling
    tracking until *after* control_blind_stop() succeeds (see its own
    docstring for why) - so when it fails instead, nothing has been torn
    down yet: is_closing, _move_start_time, _move_start_position and the
    live tracking task are all exactly as they were, with no explicit
    "restore" step needed and nothing to restart. Only _target_position,
    which this method clears unconditionally up front (see its own
    docstring for why), needs putting back on this path.
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.FAILED)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._attr_is_closing = True
    cover._move_start_time = 123.0
    cover._move_start_position = 80
    cover._target_position = 0
    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_stop_cover()

    assert cover._attr_is_closing is True
    assert cover._attr_is_opening is False
    assert cover._move_start_time == 123.0
    assert cover._move_start_position == 80
    assert cover._target_position == 0
    assert cover._position_update_task is fake_task
    fake_task.cancel.assert_not_called()
    cover._start_position_tracking.assert_not_called()


async def test_async_stop_cover_does_not_touch_idle_state_when_stop_fails(
    hass: HomeAssistant,
) -> None:
    """A failed stop on an already-idle cover must not spin up tracking.

    Companion to the regression test above: with nothing torn down until
    control_blind_stop() succeeds, a failed stop on a cover that was never
    moving in the first place has nothing to restore, and must not call
    _start_position_tracking() either.
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.FAILED)
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    with pytest.raises(HomeAssistantError):
        await cover.async_stop_cover()

    cover._start_position_tracking.assert_not_called()
    assert cover._position_update_task is None


async def test_async_stop_cover_clears_target_before_awaiting_control_blind_stop(
    hass: HomeAssistant,
) -> None:
    """_target_position must already be None by the time the write goes out.

    Position tracking is deliberately left running across the await below
    (see async_stop_cover()'s own docstring) - but _async_position_update_
    loop's own auto-stop-at-target branch only triggers while a target is
    still set, and must not fire its own, second control_blind_stop() for
    this same blind while this one is still in flight. Checking inside
    control_blind_stop()'s own side effect, rather than only after
    async_stop_cover() returns, confirms the target is cleared *before*
    the write goes out - not merely by the time the whole call finishes,
    which a clear placed after the await would also satisfy without
    closing the actual race.
    """
    seen_target_during_call: list[int | None] = []

    async def _record_target(*_args: object, **_kwargs: object) -> StopOutcome:
        seen_target_during_call.append(cover._target_position)
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(side_effect=_record_target)
    cover = _build_cover(hass, api)
    cover._target_position = 42

    await cover.async_stop_cover()

    assert seen_target_during_call == [None]


async def test_async_stop_cover_does_not_cancel_tracking_before_stop_succeeds(
    hass: HomeAssistant,
) -> None:
    """Tracking must stay live for as long as control_blind_stop() is in flight.

    Regression guard for the actual bug this fix addresses: cancelling the
    tracking task (or reading its estimate) before the stop write has
    happened reads a stale position under contention - see the test right
    after this one, and async_stop_cover()'s own docstring, for the
    real-hardware numbers this came from.
    """
    task = asyncio.ensure_future(asyncio.sleep(100))
    still_live_when_called = False

    async def _check_still_tracking(*_args: object, **_kwargs: object) -> StopOutcome:
        nonlocal still_live_when_called
        still_live_when_called = cover._position_update_task is task and not task.done()
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(side_effect=_check_still_tracking)
    cover = _build_cover(hass, api)
    cover._attr_is_closing = True
    cover._move_start_time = time.monotonic()
    cover._move_start_position = 80
    cover._position_update_task = task

    await cover.async_stop_cover()

    assert still_live_when_called is True
    assert cover._position_update_task is None
    assert task.cancelled()


async def test_async_stop_cover_freezes_position_from_elapsed_time_after_stop_returns(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The frozen position must reflect when the stop actually transmitted.

    Regression test for the real bug: async_stop_cover() used to call
    _update_position() (and so freeze current_cover_position) *before*
    awaiting control_blind_stop() - using elapsed time up to the instant
    the service was called, not up to whenever the write actually reached
    the stick. Under contention from another blind sharing the hub-wide
    _move_lock (see api.py), control_blind_stop() can take over a second
    to actually write - confirmed from a real two-blind test log where
    exactly this gap, on its own, put the frozen estimate about 6
    percentage points away from where the blind had actually gotten to by
    the time the stop really went out. Advancing the fake clock *inside*
    control_blind_stop()'s own await, before it returns, reproduces that
    gap deterministically: the frozen position must reflect the clock
    *after* the advance, not before it.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    async def _delayed_stop(*_args: object, **_kwargs: object) -> StopOutcome:
        # Stands in for a real transmit queued behind another blind's own
        # command - see STOP_RETRY_BUDGET's and _move_lock's own comments
        # in api.py for why this is a realistic, not a worst-case, gap.
        clock.advance(1.5)
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(side_effect=_delayed_stop)
    cover = _build_cover(hass, api)
    cover._travel_time_close = 50.0
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_position = 100
    cover._move_start_time = time.monotonic()

    await cover.async_stop_cover()

    # 1.5s elapsed at 50s full travel = 3 percentage points, so the frozen
    # position must be 97 - not 100, which is what a freeze taken before
    # control_blind_stop()'s own 1.5s advance would have produced instead.
    assert cover._attr_current_cover_position == 97
    assert cover._attr_is_closing is False
    assert cover._move_start_time is None


async def test_async_stop_cover_reports_the_move_start_as_previous_position(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression - the same fix as _apply_decoded_event()'s own STOPPED
    branch (test_handle_event_stopped_uses_the_move_start_position_as_
    previous), reached via a different trigger: a stop issued by Home
    Assistant itself (the normal cover card's Stop button, or a script or
    automation calling cover.stop_cover) runs through this method, never
    through a STOPPED echo's own _apply_decoded_event() branch - so the
    same previous_position staleness (diagnostics only ever keeps the
    single most recent record per device, and the live loop's own
    elapsed-time ticks had already overwritten it well before this stop
    even landed) needed its own, separate fix here too. previous_position
    now reads self._last_known_move_start_position - where this move
    actually began - instead of the live estimate's own last tick taken
    just before this same call's own _update_position() recomputes it.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 83
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True

    clock.advance(3.3)  # 16.5% of the 20s close travel time: 100 - 16.5 -> 83
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 83
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=100,
        new_position=83,
        position_source=cover._position_source_kind,
        confirmed_since_restart=cover._position_confirmed_since_restart,
        status="estimated",
    )


async def test_async_stop_cover_reports_opening_as_the_executed_direction(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors the closing case in test_async_stop_cover_reports_the_move_
    start_as_previous_position above for the opening direction, without
    advancing the clock - the one thing this test is actually about is the
    direction label itself, not the frozen-position arithmetic the other
    test already covers.

    direction="stop" used to be a hardcoded literal in this method,
    unconditional regardless of which way the blind had actually been
    moving - same bug, same fix, as _apply_decoded_event()'s own STOPPED
    branch, applied here separately since neither branch calls the other.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 50
    cover._move_start_time = clock()
    cover._move_start_position = 50

    await cover.async_stop_cover()

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="opening",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=cover._position_confirmed_since_restart,
        status="estimated",
    )


async def test_async_stop_cover_falls_back_to_stop_label_when_idle(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_handle_event_stopped_falls_back_to_stop_label_when_idle
    for this method's own, separate direction/previous_position fix: the
    "stop" label and previous-equals-new are kept for a stop pressed on an
    already-stationary cover, with no move in progress to report a
    direction for and no self._move_start_position to report as
    "previous".
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 50

    await cover.async_stop_cover()

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=cover._position_confirmed_since_restart,
        status="estimated",
    )


async def test_async_stop_cover_reports_stop_not_opening_for_a_queued_unstarted_call(
    hass: HomeAssistant,
) -> None:
    """Regression (R1, found in a later review round): a stop landing on
    a newer open/close call that is still only queued for the lock -
    its own write has not gone out yet - must report direction="stop",
    not "opening"/"closing", to diagnostics.

    was_opening_before_stop/was_closing_before_stop alone can be True
    here with no real motor movement ever having started: a newer
    async_open_cover()/async_close_cover() call sets self._attr_is_
    opening/is_closing optimistically before its own write (see that
    method's own docstring). previous_position already correctly fell
    back to the live, unchanged position for exactly this case (see
    test_async_stop_cover_reports_opening_as_the_executed_direction's
    sibling tests above) by also requiring self._move_start_time is not
    None - executed_direction used to skip that same check, so it still
    reported "opening" even though nothing had actually executed.
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 50
    cover._move_start_time = None
    cover._move_start_position = None

    await cover.async_stop_cover()

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=cover._position_confirmed_since_restart,
        status="estimated",
    )


async def test_async_stop_cover_on_idle_cover_after_a_real_concluded_move_shows_live(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end regression, found in a second round of review ("Stopp
    auf stehendem Rollladen" showing e.g. "100->49" instead of "49->49"):
    once a real move has actually concluded - via async_close_cover()'s
    own real move-start bookkeeping and a real STOPPED echo's own real
    conclusion, neither one hand-poked here - a later stop pressed on the
    now genuinely idle cover must report the live, resting position as
    both "previous" and "new", not the earlier move's own, by-now-stale
    start. Exercises the actual code paths that set and consume
    self._last_known_move_start_position/self._move_start_report_pending
    (see each one's own comment in __init__), rather than assigning
    either field directly - the mutation-testing gap found in review,
    where the existing suite could not tell the real bookkeeping apart
    from a test that only ever pokes the field it is meant to protect.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 100

    # A real move, started the real way.
    await cover.async_close_cover()
    assert cover._last_known_move_start_position == 100
    assert cover._move_start_report_pending is True

    # That same move concludes for real, partway through, via a genuine
    # STOPPED echo - exactly like test_handle_event_stopped_uses_the_
    # move_start_position_as_previous above, but reached by actually
    # driving async_close_cover() first rather than hand-setting
    # _move_start_position/_last_known_move_start_position to start from.
    clock.advance(10.2)  # just over half of the 20s close travel time
    cover._handle_event(EVENT_STOPPED)
    assert cover._move_start_report_pending is False
    live_position_at_conclusion = cover._attr_current_cover_position
    api.record_position_update.reset_mock()

    # Later, with nothing in progress, a second stop is pressed on the
    # now genuinely idle cover.
    await cover.async_stop_cover()

    assert live_position_at_conclusion != 100  # sanity: a real move happened
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=live_position_at_conclusion,
        new_position=live_position_at_conclusion,
        position_source=cover._position_source_kind,
        confirmed_since_restart=cover._position_confirmed_since_restart,
        status="estimated",
    )


async def test_async_stop_cover_then_real_stopped_echo_both_report_the_move_start(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end regression for K1 (found in review): async_stop_cover()'s
    own report is optimistic, sent before the motor's own STOPPED echo for
    the same stop arrives - the common case for an echo-capable motor.
    Before this fix, async_stop_cover() consumed self._move_start_report_
    pending immediately, so the real echo that follows shortly after fell
    back to the live position, overwriting the one diagnostics slot back
    to "previous == new" - exactly the bug v1.12.2 set out to fix. Both
    reports must now show the real move start; exercises the actual
    async_close_cover()/async_stop_cover()/_handle_event() call paths
    rather than hand-poking the fields they are meant to protect.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 100

    await cover.async_close_cover()
    clock.advance(3.3)  # 16.5% of the 20s close travel time: 100 - 16.5 -> 83

    await cover.async_stop_cover()
    _, stop_kwargs = api.record_position_update.call_args
    assert stop_kwargs["previous_position"] == 100
    assert cover._move_start_report_pending is True

    api.record_position_update.reset_mock()
    cover._handle_event(EVENT_STOPPED)
    _, echo_kwargs = api.record_position_update.call_args
    assert echo_kwargs["previous_position"] == 100
    assert echo_kwargs["new_position"] == cover._attr_current_cover_position
    assert cover._move_start_report_pending is False


async def test_async_stop_cover_snaps_a_near_zero_targetless_close_to_zero(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression - mirrors test_handle_event_stopped_snaps_a_near_zero_
    targetless_close_to_zero for this method's own, separate snap-to-
    endstop fix: an untargeted Home-Assistant-issued stop landing within
    NEAR_END_STOP_SNAP_TOLERANCE_PERCENT of 0%, having also started within
    that same tolerance of 100%, snaps to the exact endstop here too - not
    only when a hardware echo confirms the equivalent stop.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s close travel time: lands near 0%
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_async_stop_cover_snaps_a_near_full_targetless_open_to_100(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_async_stop_cover_snaps_a_near_zero_targetless_close_to_
    zero above for the opening/100% side - confirms was_opening_before_
    stop/was_closing_before_stop are not swapped relative to each other
    anywhere in the new check.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 0
    cover._move_start_time = clock()
    cover._move_start_position = 0
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s open travel time: lands near 100%
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False


async def test_async_stop_cover_does_not_snap_a_close_started_mid_travel(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NEAR_END_STOP_SNAP_TOLERANCE_PERCENT still also requires the move to
    have *started* near the opposite edge here, even though
    _apply_decoded_event()'s own STOPPED branch has since dropped that
    requirement for an untargeted move (see test_handle_event_stopped_
    snaps_a_near_zero_close_started_mid_travel, and NEAR_END_STOP_SNAP_
    TOLERANCE_PERCENT's own comment in const.py, for why that branch could
    relax it and this method deliberately does not): a Home-Assistant-
    issued stop - this method's own trigger - can genuinely mean "stop
    deliberately a few percent short of this edge", so starting at 80%
    (nowhere near the opposite edge, 100%) and landing near 0% must still
    be left exactly at the raw estimate here, not forced to 0.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 80
    cover._move_start_time = clock()
    cover._move_start_position = 80  # nowhere near the opposite edge (100%)
    cover._target_position = None  # no intermediate target was set for this move

    clock.advance(15.6)  # (80 - 2) / 100 * 20s: estimate lands at ~2%
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 1
    assert cover._attr_is_closed is False


async def test_async_stop_cover_snapped_to_endstop_persists_as_confirmed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_handle_event_stopped_snapped_to_endstop_persists_as_
    confirmed: an actual endstop snap (see test_async_stop_cover_snaps_a_
    near_zero_targetless_close_to_zero above) is a genuine confirmation
    and must refresh CONF_LAST_CONFIRMED_POSITION, unlike the ordinary
    mid-travel case (test_async_stop_cover_mid_travel_does_not_persist_
    as_confirmed below).
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s close travel time: snaps to 0
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 0
    cover._persist_last_confirmed_position.assert_called_once_with(0)


async def test_async_stop_cover_unconfirmed_near_zero_close_does_not_snap_or_persist(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression - found in review: the exact same near-edge/started-near-
    the-opposite-edge shape that snaps and durably persists on a CONFIRMED
    outcome (test_async_stop_cover_snaps_a_near_zero_targetless_close_to_
    zero and test_async_stop_cover_snapped_to_endstop_persists_as_confirmed
    above) must do neither when the stop itself was never confirmed
    accepted by the stick - nothing here knows whether the motor actually
    stopped at all, let alone landed at a true endstop, so the raw,
    pre-snap elapsed-time estimate must be left exactly as uncertain as any
    other UNCONFIRMED stop.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.UNCONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # identical shape to the CONFIRMED snap test above
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 1  # raw estimate, not snapped to 0
    assert cover._attr_is_closed is False
    cover._persist_last_confirmed_position.assert_not_called()


async def test_async_stop_cover_mid_travel_does_not_persist_as_confirmed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_handle_event_stopped_mid_travel_does_not_persist_as_
    confirmed: an ordinary mid-travel stop (the common case - nowhere near
    either edge) only ever has _update_position()'s raw elapsed-time
    estimate to report, so it must not durably persist as this blind's
    own CONF_LAST_CONFIRMED_POSITION backup.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    clock.advance(3.3)  # 16.5% of the 20s close travel time: mid-travel, ~83%
    await cover.async_stop_cover()

    assert cover._attr_current_cover_position == 83
    cover._persist_last_confirmed_position.assert_not_called()


async def test_async_stop_cover_corrects_for_resend_padding_after_a_confirmed_ack(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported position must reflect when the stop actually took
    effect, not whenever control_blind_stop() happens to return.

    Regression coverage for the fix described in this method's own
    docstring: control_blind_stop() is mocked here to advance the clock
    twice - once for the stick's own primary-write accept (appending to
    acked_at_out right there, exactly as the real method does), and
    again for its own best-effort extra resends, which the real method
    would spend genuine wall-clock time on after that accept, before
    ever returning.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()

    async def fake_control_blind_stop(
        *_args: object, acked_at_out: list[float] | None = None, **_kwargs: object
    ) -> StopOutcome:
        clock.advance(2.0)
        if acked_at_out is not None:
            acked_at_out.append(clock())
        clock.advance(3.0)
        return StopOutcome.CONFIRMED

    api.control_blind_stop = AsyncMock(side_effect=fake_control_blind_stop)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    await cover.async_stop_cover()

    # ack (2.0s) + STOP_COMMAND_LATENCY_SECONDS (1.2s) = 3.2s -> 32% of the
    # 10.0s close time -> 68 in exact math, not the 50 that reading plain
    # "now" (5.0s) would give - this float chain itself lands a hair under
    # 68.0, which int() truncates down to 67, still clearly the corrected
    # answer rather than the uncorrected one - caught by real CI.
    assert cover._attr_current_cover_position == 67


async def test_async_stop_cover_as_of_correction_is_clamped_to_not_read_later_than_now(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The corrected timestamp must never read later than the real "now".

    Companion to test_async_stop_cover_corrects_for_resend_padding_after_
    a_confirmed_ack above: here control_blind_stop() returns quickly after
    its own accept - faster than STOP_COMMAND_LATENCY_SECONDS, plausible
    once a real STOPPED echo cuts its remaining resends short (see that
    method's own comment on _stop_confirmed_at) - so the ack time plus
    that allowance would land *after* this call actually returns. The min()
    clamp in this method's own docstring exists for exactly this, falling
    back to the same "now" this method always used before this fix.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()

    async def fake_control_blind_stop(
        *_args: object, acked_at_out: list[float] | None = None, **_kwargs: object
    ) -> StopOutcome:
        clock.advance(2.0)
        if acked_at_out is not None:
            acked_at_out.append(clock())
        clock.advance(0.5)
        return StopOutcome.CONFIRMED

    api.control_blind_stop = AsyncMock(side_effect=fake_control_blind_stop)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    await cover.async_stop_cover()

    # Uncorrected "now" (2.5s) -> 75. The ack+latency candidate (3.2s)
    # would read later than that and is clamped away rather than used.
    assert cover._attr_current_cover_position == 75


async def test_async_stop_cover_each_call_gets_its_own_fresh_acked_at_out(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later stop must never see an earlier stop's own accept time.

    Regression guard for the race a shared, device-keyed dict - what an
    earlier version of this fix used in api.py, read back only later
    through a separate getter - could suffer (see control_blind_stop()'s
    own acked_at_out paragraph there): confirms async_stop_cover() passes
    a brand new, empty list to every one of its own control_blind_stop()
    calls, never one left over from an earlier call on this same entity
    - checked directly on the way in below, not only inferred from the
    two calls' own, different results.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    seen_lists: list[list[float]] = []

    async def fake_control_blind_stop(
        *_args: object, acked_at_out: list[float] | None = None, **_kwargs: object
    ) -> StopOutcome:
        assert acked_at_out is not None
        # Never left over from an earlier call.
        assert acked_at_out == []
        seen_lists.append(acked_at_out)
        acked_at_out.append(clock())
        return StopOutcome.CONFIRMED

    api.control_blind_stop = AsyncMock(side_effect=fake_control_blind_stop)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]

    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None
    clock.advance(2.0)
    await cover.async_stop_cover()
    assert cover._attr_current_cover_position == 80

    cover._attr_is_closing = True
    cover._attr_current_cover_position = 80
    cover._move_start_time = clock()
    cover._move_start_position = 80
    cover._target_position = None
    clock.advance(1.0)
    await cover.async_stop_cover()
    assert cover._attr_current_cover_position == 70

    assert len(seen_lists) == 2
    assert seen_lists[0] is not seen_lists[1]
    assert seen_lists == [[1002.0], [1003.0]]


async def test_async_stop_cover_unconfirmed_outcome_never_uses_the_ack_time_correction(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """confirmed is this correction's own first condition for a reason.

    Mirrors the identical, separate defensive requirement the endstop-snap
    condition elsewhere in this same method already has for the same
    StopOutcome (see this method's own docstring): an UNCONFIRMED outcome
    must keep reading the position as of "now" even if acked_at_out
    somehow still ends up with an entry in it - never something the real
    control_blind_stop() does (see its own docstring), but exercised
    directly here, with a real gap between the ack and "now" (mirroring
    the CONFIRMED sibling test above), so this test actually proves the
    confirmed check rather than relying on the min() clamp alone to make
    the two cases look the same by coincidence - found in review.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()

    async def fake_control_blind_stop(
        *_args: object, acked_at_out: list[float] | None = None, **_kwargs: object
    ) -> StopOutcome:
        clock.advance(2.0)
        if acked_at_out is not None:
            acked_at_out.append(clock())
        clock.advance(3.0)
        return StopOutcome.UNCONFIRMED

    api.control_blind_stop = AsyncMock(side_effect=fake_control_blind_stop)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    await cover.async_stop_cover()

    # Correct (confirmed gate holds): plain "now" (5.0s elapsed) -> 50.
    # Without the gate, ack (2.0s) + STOP_COMMAND_LATENCY_SECONDS (1.2s)
    # = 3.2s elapsed would instead give 68 - a different, wrong number
    # that proves the gate matters, not a coincidental match.
    assert cover._attr_current_cover_position == 50


async def test_async_stop_cover_fallback_leaves_a_racing_retarget_untouched(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A racing same-direction retarget's own target must survive this fallback.

    This general fallback - reached here via an ordinary CONFIRMED stop -
    never touches self._target_position, unlike the FAILED and
    backstop-exhaustion branches handled elsewhere in this method. On
    its face that looks like a staleness hazard, but is deliberately
    correct: a different, newer async_set_cover_position() call's own
    synchronous write can land during control_blind_stop()'s own await
    (simulated here exactly as test_async_stop_cover_fallback_
    does_not_clobber_a_newer_move does for its own is_opening/is_closing
    case) and leave self._target_position holding its own, live target -
    which must come through this fallback's own cleanup completely
    untouched, not reset to None, since _async_open_cover_body()'s/_async_
    close_cover_body()'s own is_redundant_resend re-arm (or, on its own
    write failing instead, its own _preserve_target handling) is what
    actually resolves it, not this method.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.cover")

    async def _confirmed_while_a_retarget_already_landed(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        # Stands in for a different, newer async_set_cover_position()
        # call's own first, synchronous write (self._target_position =
        # target_position) landing while this stop's own control_blind_
        # stop() is still suspended.
        cover._target_position = 30
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=_confirmed_while_a_retarget_already_landed
    )
    cover = _build_cover(hass, api)
    cover._travel_time_close = 50.0
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_position = 100
    cover._move_start_time = time.monotonic()

    await cover.async_stop_cover()

    # The ordinary fallback still runs for this, still-same-direction
    # move - is_closing clears exactly as the companion test above
    # asserts...
    assert cover._attr_is_closing is False
    assert cover._position_source_kind == "HA command"
    # ...but the racing retarget's own target must survive completely
    # untouched, for that call's own logic to resolve.
    assert cover._target_position == 30
    assert any(
        "a newer target already claimed" in record.message for record in caplog.records
    )


async def test_async_stop_cover_fallback_does_not_clobber_a_newer_move(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard: a stale stop must not clobber a newer move's state.

    A stop whose own control_blind_stop() call is still suspended - here
    because a different, newer async_open_cover() call for this same
    device already set its own is_opening/is_closing (its own very
    first line, no await of its own first) while this call's own await
    of control_blind_stop() was still pending - must not fall through
    to the ordinary stick-ack-only cleanup once that await resolves:
    doing so would clobber the newer move's own is_opening/is_closing,
    move_start_* and tracking task with state meant for the move this
    stop actually targeted, freezing the dashboard until the next
    command. The newer move's state (simulated
    here exactly as test_async_close_cover_skips_reset_for_redundant_
    resend above does for its own already-in-progress case) must come
    through this call completely untouched.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.cover")

    async def _stop_while_a_newer_open_already_took_over(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        # Stands in for a real dashboard "open" tap racing in while this
        # stop is still in flight: async_open_cover()'s own very first
        # lines (no await before them) flip these two and nothing else,
        # before its own control_blind_with_retry() or tracking loop ever
        # runs - exactly the window this test is closing.
        cover._attr_is_opening = True
        cover._attr_is_closing = False
        return StopOutcome.CONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=_stop_while_a_newer_open_already_took_over
    )
    cover = _build_cover(hass, api)
    cover._async_cancel_position_tracking = AsyncMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True  # the move this stop call was actually sent for
    cover._attr_current_cover_position = 60

    fake_task = MagicMock()
    fake_task.done.return_value = False
    cover._position_update_task = fake_task  # the newer open's own tracking
    cover._move_start_time = 999.0  # the newer open's own baseline
    cover._move_start_position = 54

    await cover.async_stop_cover()

    # The newer move's state must come through exactly as it set it - none
    # of it read back from this call's own fallback, which was written for
    # the close this stop call actually targeted, not the open that
    # superseded it.
    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._position_update_task is fake_task
    assert cover._move_start_time == 999.0
    assert cover._move_start_position == 54
    assert cover._attr_current_cover_position == 60
    cover._async_cancel_position_tracking.assert_not_awaited()
    assert any(
        "a newer move already started for this device" in record.message
        for record in caplog.records
    )


async def test_async_stop_cover_failed_outcome_does_not_clobber_a_newer_target(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard for the same bug class, in the FAILED branch.

    The FAILED branch restores self._target_position from
    previous_target_position unconditionally, with no re-check that
    nothing else claimed the target slot while control_blind_stop()
    above was suspended - the same hazard already handled for
    is_opening/is_closing. Here, a different, newer
    async_set_cover_position() call's own synchronous write
    (self._target_position = target_position) lands during that same
    await, before this stop's own write fails. The newer call's target
    must survive completely untouched, not be overwritten with this
    stale call's own, now-irrelevant previous target.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.cover")

    async def _fail_while_a_newer_target_already_landed(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        # Stands in for a different, newer async_set_cover_position()
        # call's own first, synchronous write landing while this stop's
        # own control_blind_stop() is still suspended - see async_set_
        # cover_position()'s own self._target_position = target_position.
        cover._target_position = 30
        return StopOutcome.FAILED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=_fail_while_a_newer_target_already_landed
    )
    api.transmit_block_reason = "disconnected"  # stable code, see api.py
    cover = _build_cover(hass, api)
    cover._target_position = 50  # the target this stop call itself cleared

    with pytest.raises(HomeAssistantError):
        await cover.async_stop_cover()

    assert cover._target_position == 30
    assert any(
        "a newer move already claimed its own target" in record.message
        for record in caplog.records
    )


async def test_async_stop_cover_reports_unconfirmed_without_raising(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A manual stop must stay responsive on UNCONFIRMED, not raise or hang.

    Unlike the auto-stop-at-target loop (which can afford to keep retrying
    for up to AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS - see its own tests
    below), a manual stop press must not wait any longer than control_
    blind_stop() itself already does internally: StopOutcome.UNCONFIRMED
    here still completes the same way StopOutcome.CONFIRMED does (freezes
    the estimate, stops tracking, clears is_opening/is_closing) rather than
    raising HomeAssistantError the way FAILED does - a write genuinely went
    out, it is simply not provably accepted. What changes is honesty about
    that: _position_source_kind must reflect this was not positively
    confirmed, and a warning must say so, rather than this being logged
    identically to a confirmed stop the way it was before StopOutcome
    existed.
    """
    caplog.set_level(logging.WARNING, logger="custom_components.schellenberg_usb.cover")
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.UNCONFIRMED)
    cover = _build_cover(hass, api)
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._move_start_position = 50
    cover._move_start_time = time.monotonic()

    await cover.async_stop_cover()

    assert cover._attr_is_closing is False
    assert cover._move_start_time is None
    assert cover._position_source_kind == "unconfirmed stop"
    assert any("not confirmed accepted" in record.message for record in caplog.records)


async def test_position_loop_stops_at_a_partial_target(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 40),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40

    await cover._async_position_update_loop()

    # This is functionally a stop too, so it must end this same blind's own
    # move-retry loop first - see cancel_pending_move()'s own docstring and
    # test_async_stop_cover_cancels_a_pending_move_for_this_device_first
    # above for the collision this prevents.
    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )
    # control_blind_stop() is what now waits for the move's own open/close
    # transmission to be clear of the transmitter before writing - see its
    # own docstring and test_api.py - so this loop only needs to call it,
    # not wait separately itself.
    api.control_blind_stop.assert_awaited_once_with(
        cover._command_enum,
        device_id=cover._command_device_id,
        stop_resends=cover._stop_resends,
        stop_resend_delay=cover._stop_resend_delay,
    )
    assert cover._target_position is None
    # Regression guard: before this fix, the loop never cleared this,
    # leaving the entity reporting "closing" forever after a partial-target
    # move finished - see the matching comment in cover.py at this point.
    assert cover._attr_is_closing is False


async def test_position_loop_partial_target_reports_the_move_start_as_previous(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the same "previous == new" diagnostics gap already
    fixed for _apply_decoded_event()'s own STOPPED branch and
    async_stop_cover() also applied here - previous_position_at_target,
    captured from the live, already-converged self._attr_current_cover_
    position right as the target is reached, is what the one visible
    diagnostics entry used to show as "previous", even after a long,
    genuine move. previous_position now reads self._last_known_move_
    start_position (where this move actually began) instead.

    self._move_start_report_pending is deliberately left True afterward
    (found in review, K1): this branch's own control_blind_stop() above
    is an optimistic report, sent before any motor STOPPED echo for the
    same stop arrives - consuming the flag here would make that later,
    more authoritative echo fall back to the live position instead of
    re-confirming the same start.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 40),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40
    cover._last_known_move_start_position = 83
    cover._move_start_report_pending = True

    await cover._async_position_update_loop()

    api.record_position_update.assert_called_once()
    _, update_kwargs = api.record_position_update.call_args
    assert update_kwargs["previous_position"] == 83
    # Left pending - see this test's own docstring (K1) - so a later
    # STOPPED echo for this same stop can still re-confirm the start.
    assert cover._move_start_report_pending is True
    assert update_kwargs["new_position"] == 40


async def test_position_loop_retries_auto_stop_when_the_write_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed auto-stop write must not be treated as a successful stop.

    Regression guard: control_blind_stop()'s return
    value used to be discarded, so is_closing/is_opening/the target were
    cleared unconditionally even when the write never reached the wire -
    reporting the move as finished while the motor kept running toward its
    real end stop, and discarding the loop's own ability to act on a later,
    genuine stop. The fix retries on the next 0.2s tick instead of clearing
    state, so it must call control_blind_stop() again rather than return.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=[StopOutcome.FAILED, _LoopKeptRunning]
    )
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 40),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    assert api.control_blind_stop.await_count == 2
    # Must still be a live, untouched move so the retry (or the motor's own
    # eventual end-stop) can still be acted on - not silently discarded.
    assert cover._target_position == 40
    assert cover._attr_is_closing is True


async def test_position_loop_retries_auto_stop_when_the_write_is_unconfirmed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An UNCONFIRMED auto-stop write must not be treated as a successful stop either.

    If control_blind_stop() returned a bare bool, STOP_RETRY_BUDGET's own
    exhausted-fallback write - sent, but nothing confirms the stick (let
    alone the motor) ever saw it - would be indistinguishable from a
    genuinely stick-accepted stop: this loop could finalize on the
    strength of it while the blind kept physically moving to its own end
    stop, with the dashboard frozen at the stale percentage already
    committed to. StopOutcome.UNCONFIRMED must retry next tick, exactly
    like FAILED already does (see the test above), not finalize - see
    test_position_loop_backstop_reports_unknown_after_prolonged_
    unconfirmed_stops below for how long it may keep retrying.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=[StopOutcome.UNCONFIRMED, _LoopKeptRunning]
    )
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 40),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    assert api.control_blind_stop.await_count == 2
    # Same assertions as the FAILED case above, for the same reason: must
    # still be a live, untouched move so the retry (or the motor's own
    # eventual end-stop) can still be acted on - not silently discarded.
    assert cover._target_position == 40
    assert cover._attr_is_closing is True


async def test_position_loop_backstop_reports_unknown_after_prolonged_unconfirmed_stops(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retrying an unconfirmed auto-stop is not unbounded.

    Companion to the UNCONFIRMED-retries test above: retrying forever would
    just trade one false-confidence bug (a stale, wrong percentage treated
    as a confirmed stop) for another (an entity that looks like it is still
    confidently tracking a position it can no longer vouch for at all).
    Once AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS has genuinely elapsed
    since the first attempt at this stop, the loop must give up and report
    the position as unknown (None, Home Assistant's own representation for
    this, already used elsewhere in this integration) rather than leave the
    stale, already-snapped target percentage on the dashboard looking as
    trustworthy as a confirmed one.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    caplog.set_level(logging.ERROR, logger="custom_components.schellenberg_usb.cover")
    call_count = 0

    async def _unconfirmed_then_past_the_backstop(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Still well inside the backstop - proves this isn't simply a
            # one-strike give-up disguised as a budget.
            clock.advance(1.0)
        else:
            clock.advance(AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS)
        return StopOutcome.UNCONFIRMED

    api = MagicMock()
    api.control_blind_stop = AsyncMock(side_effect=_unconfirmed_then_past_the_backstop)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 40),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40
    cover._move_start_time = clock()
    cover._move_start_position = 50
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True

    await cover._async_position_update_loop()

    assert api.control_blind_stop.await_count == 2
    # Gives up for real this time: no more retrying, and the dashboard must
    # not keep showing the stale, already-snapped 40% with no real backing
    # any more - nor "closing", which is just as much a confidence claim
    # this loop can no longer make.
    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    assert cover._move_start_time is None
    assert cover._move_start_position is None
    assert cover._target_position is None
    assert cover._pending_auto_stop_since is None
    # Consumed like any other unconfirmed conclusion (found in review,
    # W3/mutation testing) - a later, unrelated report must not show this
    # abandoned move's own stale start.
    assert cover._move_start_report_pending is False
    assert any("still unconfirmed" in record.message for record in caplog.records)


async def test_position_loop_backstop_resets_after_a_retarget_mid_unconfirmed_retry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retarget landing while UNCONFIRMED must not inherit the old clock.

    self._pending_auto_stop_since must be cleared not only on
    StopOutcome.CONFIRMED or on the backstop's own exhaustion, but also
    when a retarget (or a direction-reversal cancellation; see
    _async_cancel_position_tracking()'s own comment) lands while still
    UNCONFIRMED/FAILED and retrying. A stale timestamp left over from the
    *old* target could otherwise survive into a completely different,
    later episode and silently eat into (or exhaust outright) its own
    AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS budget before that episode's
    very first attempt. Exercised here via a same-task retarget
    (the same gap test_position_loop_keeps_tracking_a_same_direction_
    retarget_mid_stop covers for the CONFIRMED case) rather than an actual
    cancel+restart, to isolate this loop's own re-stamping logic from
    _async_cancel_position_tracking()'s separate, already-straightforward
    clearing.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    call_count = 0

    async def _unconfirmed_retarget_then_unconfirmed_again(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Burns almost this episode's whole budget against the
            # *original* target (40) before a retarget lands.
            clock.advance(AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS - 1.0)
            cover._target_position = 25
            return StopOutcome.UNCONFIRMED
        if call_count == 2:
            # ... then only a couple more seconds against the *new*
            # target (25). If the old timestamp leaked through, the
            # combined elapsed time (almost the full budget, plus this)
            # would already exceed AUTO_STOP_CONFIRMATION_BACKSTOP_
            # SECONDS and the loop would wrongly give up right here, on
            # this target's very first attempt.
            clock.advance(2.0)
            return StopOutcome.UNCONFIRMED
        raise _LoopKeptRunning

    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=_unconfirmed_retarget_then_unconfirmed_again
    )
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", cover._target_position),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40
    cover._move_start_time = clock()
    cover._move_start_position = 50

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    # Three calls: proves the loop neither gave up prematurely right after
    # the retarget (call 2, the old-bug outcome) nor got stuck retrying the
    # stale 40 target forever instead of noticing 25.
    assert api.control_blind_stop.await_count == 3
    assert cover._target_position == 25
    assert cover._attr_is_closing is True
    # The clock was actually re-stamped for the new target, not merely
    # "happened to not exceed the budget" by coincidence.
    assert cover._pending_auto_stop_target == 25
    assert cover._pending_auto_stop_since == pytest.approx(
        1_000.0 + AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS - 1.0
    )


async def test_position_loop_backstop_exhaustion_does_not_clobber_a_retarget(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard for the same bug class, in the backstop-exhaustion path.

    Unlike the sibling test above - a retarget landing on some
    *earlier*, still-retrying attempt, which self-corrects on the very
    next tick's own fresh target_when_stop_was_sent - the one attempt
    whose own clock.advance() happens to cross
    AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS itself needs its own
    protection: a retarget landing in that exact attempt's own await
    must not fall straight into the backstop-exhaustion branch's
    unconditional clear, wiping out the brand new target (and
    is_closing/tracking) a retarget call had already claimed moments
    earlier in that same await, and ending this task via return with
    nothing left to track or auto-stop the new leg at all.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    caplog.set_level(logging.DEBUG, logger="custom_components.schellenberg_usb.cover")
    call_count = 0

    async def _retarget_then_cross_the_backstop_on_the_same_attempt(
        *_args: object, **_kwargs: object
    ) -> StopOutcome:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Stands in for a same-direction retarget (a fresh
            # set_cover_position() call) landing during *this* attempt's
            # own control_blind_stop() await - its own first synchronous
            # write already pointed self._target_position at its own new
            # value before this same attempt's own clock.advance() below
            # crosses the backstop.
            cover._target_position = 25
            clock.advance(AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS)
            return StopOutcome.UNCONFIRMED
        raise _LoopKeptRunning

    api = MagicMock()
    api.control_blind_stop = AsyncMock(
        side_effect=_retarget_then_cross_the_backstop_on_the_same_attempt
    )
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", cover._target_position),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40  # the stale target this attempt was sent for
    cover._move_start_time = clock()
    cover._move_start_position = 50

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    # Reached a second attempt - against the new target - rather than
    # returning from inside the first attempt's own backstop-exhaustion
    # cleanup.
    assert api.control_blind_stop.await_count == 2
    # The retarget's own state must come through exactly as it set it -
    # none of it read back from this attempt's own backstop-exhaustion
    # cleanup, which was written for the stale 40 target this attempt
    # actually sent a stop for, not the 25 that superseded it.
    assert cover._target_position == 25
    assert cover._attr_is_closing is True
    assert cover._attr_current_cover_position == 25
    assert cover._move_start_time == 1_000.0
    assert cover._move_start_position == 50
    assert any(
        "a newer retarget already claimed this device" in record.message
        for record in caplog.records
    )


async def test_position_loop_times_out_after_the_outer_budget_is_exhausted(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The whole loop, not just the auto-stop retry sub-step, is bounded.

    POSITION_UPDATE_LOOP_TIMEOUT_SECONDS bounds
    _async_position_update_loop()'s own total running time, regardless of
    which branch it is stuck in - unlike AUTO_STOP_CONFIRMATION_BACKSTOP_
    SECONDS above, which only times the auto-stop-at-target retry sub-loop
    and never engages for a plain open()/close() at all (target_position
    is None there). Exercised here via exactly that plain-close scenario,
    with its own position estimate pinned well short of the 0% end stop no
    matter how much simulated time passes, so neither the ordinary
    "reached fully closed" branch nor the auto-stop backstop can be what
    ends this loop - only this outer timeout can.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    caplog.set_level(logging.ERROR, logger="custom_components.schellenberg_usb.cover")
    call_count = 0

    def _pinned_position_update() -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Still well inside the budget - proves this isn't simply a
            # one-tick give-up disguised as a timeout.
            clock.advance(1.0)
        else:
            clock.advance(POSITION_UPDATE_LOOP_TIMEOUT_SECONDS)
        # Pinned short of the end stop no matter how much simulated time
        # passes - the real _update_position() is a monotonic, clamped
        # function of elapsed time and would otherwise eventually reach 0
        # on its own, which would let the ordinary end-stop branch end
        # this loop first and defeat the point of this test.
        cover._attr_current_cover_position = 50

    api = MagicMock()
    cover = _build_cover(hass, api)
    monkeypatch.setattr(cover, "_update_position", _pinned_position_update)
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = None
    cover._move_start_time = clock()
    cover._move_start_position = 50
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    # Set to prove this outer timeout's own cleanup clears it too - unlike
    # the narrower auto-stop backstop above, this can fire mid-full-travel-
    # resync as well as mid-auto-stop, so it has to clean up after either.
    cover._full_travel_resync_direction = "closing"

    await cover._async_position_update_loop()

    assert call_count == 2
    # Same "stop trusting a stale estimate" outcome as the auto-stop
    # backstop above, reached via a completely different, outer path.
    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    assert cover._move_start_time is None
    assert cover._move_start_position is None
    assert cover._target_position is None
    assert cover._pending_auto_stop_since is None
    assert cover._pending_auto_stop_target is None
    assert cover._full_travel_resync_direction is None
    assert cover._position_source_kind == "unconfirmed - position update loop timed out"
    # Consumed like any other unconfirmed conclusion (found in review,
    # W3/mutation testing) - a later, unrelated report must not show this
    # abandoned move's own stale start.
    assert cover._move_start_report_pending is False
    assert any("still running after" in record.message for record in caplog.records)


async def test_position_loop_keeps_tracking_a_same_direction_retarget_mid_stop(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-direction retarget landing mid-stop must not be wiped out.

    _has_live_tracking_in_direction() only checks direction, not the
    target value, so async_close_cover()'s own is_redundant_resend
    piggyback path can see this exact loop/task as still live - same
    direction, not done, _move_start_* still set - and deliberately
    leave it running rather than starting a tracking task of its own,
    on the assumption that this loop will keep tracking its new target.
    This loop must therefore notice when the target has moved out from
    under it while its own control_blind_stop() for the *old* target is
    in flight: once that await returns, it must not unconditionally
    clear is_closing/_move_start_*/_target_position and return, which
    would leave the new leg's own, still-physically-continuing move with
    nothing left tracking or auto-stopping it at all. A plain
    _command_in_flight check cannot close this gap either: the new leg
    has already returned by the time this loop's stop completes, so
    nothing is "in flight" to check.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    call_count = 0

    async def _stop_side_effect(*_args: object, **_kwargs: object) -> StopOutcome:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Stands in for async_close_cover()'s own is_redundant_resend
            # branch landing while this call is in flight: by the time it
            # returns, self._target_position already points at its own,
            # newer value - set directly here rather than by actually
            # calling async_close_cover(), to isolate this loop's own
            # reaction to the race from that method's side of it (already
            # covered by the is_redundant_resend tests above).
            cover._target_position = 25
            return StopOutcome.CONFIRMED
        # Proves the loop re-evaluated against the new target on the very
        # next tick instead of having already ended itself.
        raise _LoopKeptRunning

    api.control_blind_stop = AsyncMock(side_effect=_stop_side_effect)
    cover = _build_cover(hass, api)
    # Deliberately tracks self._target_position, not a fixed 40: the first
    # tick only needs current==40 to satisfy position_reached against the
    # original target (40), but the second tick, after the retarget to 25,
    # needs current==25 to satisfy it against the *new* one - a fixed 40
    # would make the second tick's own position_reached check (40 <= 25 +
    # ~2-point lead) false, so control_blind_stop() would never be called
    # a second time and this test would hang until pytest's own timeout
    # instead of ever reaching _LoopKeptRunning. Found while independently
    # re-verifying this test's own arithmetic rather than trusting it.
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", cover._target_position),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 40
    cover._move_start_time = time.monotonic()
    cover._move_start_position = 50

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    # Called once for the original target (40) and once for the retarget
    # (25) - proof the loop kept running and re-evaluated, rather than
    # clearing everything and returning after the first, now-stale stop.
    assert api.control_blind_stop.await_count == 2
    assert cover._target_position == 25
    assert cover._attr_is_closing is True
    assert cover._move_start_time is not None
    assert cover._move_start_position is not None


class _LoopKeptRunning(Exception):
    """Marks that the position loop survived a pass without stopping.

    Used by test_position_loop_does_not_stop_early_on_a_short_uncontended_leg
    and test_position_loop_does_not_stop_before_the_compensated_lead below
    to end the loop once it has proven the point, instead of letting it
    spin forever. Deliberately not asyncio.CancelledError and deliberately
    not delivered through a real task.cancel(): both of those were tried
    here first and both crashed the pytest-xdist worker running this test -
    first as an "ERROR at teardown ... CancelledError", and
    after switching to a genuine task.cancel() on a real
    asyncio.ensure_future() task, as an unrecoverable "[gw3] node down:
    Not properly terminated" with no traceback at all. Either way,
    something about asyncio's own cancellation machinery interacting
    with a real, long asyncio.sleep() and this suite's thread-based
    pytest-timeout does not survive cleanly in that environment. An
    ordinary exception type sidesteps all of that: the loop's own
    `except asyncio.CancelledError` does not catch it, there is no Task
    object to cancel or reap, and no real sleep ever happens, so nothing
    is left for asyncio, Home Assistant's task bookkeeping, or the test
    timeout watchdog to mishandle.
    """


async def test_position_loop_does_not_stop_early_on_a_short_uncontended_leg(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short leg's own travel time must not inflate the lead.

    A short, 5s close travel time could otherwise turn a small
    uncontended baseline into a disproportionately large lead, large
    enough that a position estimate of 25% - still 5 points short of
    the literal 20% target - would satisfy the compensated threshold
    and fire the stop early. See stop_lead_percent's own comment in
    _async_position_update_loop() for why the uncontended baseline is
    zeroed outright rather than merely recomputed. Uncontended, the
    lead is exactly 0 regardless of how short the travel time is, so
    this 25% estimate must not satisfy "<=20": the loop has to keep
    waiting for the estimate to actually reach the literal target
    instead, proving short legs do not get an inflated lead.
    """

    sleep_calls = 0

    async def counting_sleep(*_args: object, **_kwargs: object) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            # See _LoopKeptRunning's own docstring above for why this is
            # how this suite ends a loop proven not to stop, rather than
            # a real cancellation.
            raise _LoopKeptRunning

    monkeypatch.setattr(asyncio, "sleep", counting_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 5.0})
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 25),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 30
    cover._target_position = 20

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    api.control_blind_stop.assert_not_awaited()
    api.cancel_pending_move.assert_not_called()
    assert cover._target_position == 20


async def test_position_loop_does_not_stop_before_the_compensated_lead(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The early trigger must not fire any earlier than the compensated lead.

    10s close travel time, uncontended: the lead (stop_latency_seconds /
    travel_time * 100 - see stop_lead_percent's own comment in
    _async_position_update_loop() for the derivation) is 0.0/10*100 = 0,
    putting the threshold at the literal target(20) alone. The estimate
    (30%) is still outside that - above it, since this is a close - so
    the loop must keep waiting rather than stopping prematurely. Same
    fixture as test_position_loop_widens_the_stop_lead_when_the_move_
    lock_is_busy below, uncontended, to show the contrast: there, the
    same 30% estimate *does* satisfy that test's own widened, contended
    threshold.
    """

    sleep_calls = 0

    async def counting_sleep(*_args: object, **_kwargs: object) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            # Looping back for a second pass proves the first one did not
            # stop early - end the test right here instead of actually
            # waiting (see _LoopKeptRunning for why this isn't a real
            # cancellation). Exactly "== 2", not "and beyond": this patches
            # asyncio.sleep globally for as long as monkeypatch keeps it
            # installed, which outlives the `with pytest.raises(...)` block
            # below and reaches into this test's own fixture teardown - the
            # `hass` fixture's cleanup does its own unrelated real sleep(s)
            # there. ">= 2" raised again on that later, unguarded call with
            # nothing left to catch it, surfacing as a separate "ERROR at
            # teardown" even though the test itself had already passed.
            # Beyond the second call, behaving like a plain instant no-op
            # sleep (the same thing every other mocked-sleep test in this
            # file already does) is harmless.
            raise _LoopKeptRunning

    monkeypatch.setattr(asyncio, "sleep", counting_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 30),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 20

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    api.control_blind_stop.assert_not_awaited()
    api.cancel_pending_move.assert_not_called()
    assert cover._target_position == 20


async def test_position_loop_widens_the_stop_lead_when_the_move_lock_is_busy(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contention for the shared transmit lock must widen the lead further.

    Exact same fixture as test_position_loop_does_not_stop_before_the_
    compensated_lead above - 10s close travel, estimate stuck at 30%,
    target 20 - which that test used to prove the plain, uncontended
    lead (now 0, threshold the literal target(20) alone) does *not* yet
    cover 30. The only difference here is api.move_lock_busy=True: the
    lead widens to include one STOP_COMMAND_LATENCY_SECONDS on top of
    that same, now-zeroed uncontended baseline (0.0 + 1.2 = 1.2s), to
    1.2/10*100 = 12 points (threshold target(20) + 12 = 32), which 30
    *does* satisfy - proving the loop actually reads move_lock_busy and
    widens the lead for it, rather than ignoring it or always capping at
    MAX_STOP_LEAD_PERCENT regardless. Real-log motivation: see
    move_lock_busy's own comment in api.py.
    """
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    api.move_lock_busy = True
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 30),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._target_position = 20

    await cover._async_position_update_loop()

    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )
    api.control_blind_stop.assert_awaited_once_with(
        cover._command_enum,
        device_id=cover._command_device_id,
        stop_resends=cover._stop_resends,
        stop_resend_delay=cover._stop_resend_delay,
    )
    assert cover._attr_current_cover_position == 20
    assert cover._target_position is None
    assert cover._attr_is_closing is False


async def test_position_loop_caps_the_stop_lead_for_a_very_short_travel_time(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The latency-compensation lead must not swallow the whole travel range.

    Regression guard: stop_lead_percent's own divisor
    (travel_time_for_lead) is floored at 0.1s, same as _update_position()'s
    - but unlike that calculation, whose final position *is* clamped to
    [0, 100], stop_lead_percent itself used to carry no matching ceiling.
    Exercised here with api.move_lock_busy=True: the uncontended baseline
    is now zeroed outright (see stop_lead_percent's own comment in
    _async_position_update_loop()), so it can no longer produce a lead
    needing capping however short travel_time_for_lead is - only the
    contended term (STOP_COMMAND_LATENCY_SECONDS) can still do that now.
    A 0.2s close time - clearly outside anything a real shutter reports,
    but exactly the kind of corrupt/legacy config value that floor exists
    for - makes the raw lead (STOP_COMMAND_LATENCY_SECONDS / 0.2 * 100)
    = 600 points: far more than the entire 0-100 range. Uncapped,
    target(30) + 600 = 630 is satisfied by any position at all, so the
    loop would fire its stop the instant it was entered, however far
    from 30 the blind actually was. Capped at MAX_STOP_LEAD_PERCENT (50),
    the threshold is a sane 80: a position of 85 - the blind has barely
    started closing from 100 - must not satisfy "85 <= 80" and must not
    stop yet.
    """

    sleep_calls = 0

    async def counting_sleep(*_args: object, **_kwargs: object) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 2:
            # See _LoopKeptRunning's own docstring above for why this is
            # how this suite ends a loop proven not to stop, rather than a
            # real cancellation.
            raise _LoopKeptRunning

    monkeypatch.setattr(asyncio, "sleep", counting_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    api.move_lock_busy = True
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 0.2})
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 85),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._target_position = 30

    with pytest.raises(_LoopKeptRunning):
        await cover._async_position_update_loop()

    api.control_blind_stop.assert_not_awaited()
    api.cancel_pending_move.assert_not_called()
    assert cover._target_position == 30


async def test_position_loop_endstop_target_skips_the_transmitter_wait_too(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit 0/100 target needs neither a wait nor a stop command.

    Extends test_position_loop_reaching_an_endstop_target_sends_no_active_stop
    (which only checks control_blind_stop) to also cover
    api.wait_for_transmitter_idle, since both are gated by the same
    needs_stop_command condition and a future change to one must not
    silently un-gate the other. api.wait_for_transmitter_idle is not
    called from this loop directly any more either way - control_blind_
    stop() does its own waiting internally - but is kept configured here
    so this would fail loudly, not silently pass, if that ever changed.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    api.wait_for_transmitter_idle = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 0),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 5
    cover._target_position = 0

    await cover._async_position_update_loop()

    api.wait_for_transmitter_idle.assert_not_awaited()
    api.control_blind_stop.assert_not_awaited()
    api.cancel_pending_move.assert_not_called()
    # Regression guard: the needs_stop_command=False branch (an explicit
    # 0/100 target) is gated by the same missing reset as the partial-
    # target branch above - see the matching comment in cover.py.
    assert cover._attr_is_closing is False


async def test_position_loop_reaching_an_endstop_target_sends_no_active_stop(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reaching an explicit target of exactly 0 percent (full close) sends no stop.

    The motor's own physical end-stop handles full travel, unlike stopping
    partway which needs an actual stop command.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 0),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 5
    cover._target_position = 0

    await cover._async_position_update_loop()

    api.control_blind_stop.assert_not_awaited()
    # No stop command here means no move-retry loop to end either - see
    # cancel_pending_move()'s own docstring on why calling it when nothing
    # for this device is in progress would be harmless but is still never
    # called here, since needs_stop_command gates both.
    api.cancel_pending_move.assert_not_called()
    assert cover._attr_is_closing is False


async def test_position_loop_set_position_endstop_also_confirms_full_travel(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reaching 0/100 via an *explicit* target (set_cover_position) must
    confirm full-travel resync exactly like the plain open_cover()/
    close_cover() path (the target_position-is-None branch further below)
    already does. Before this fix, this branch set the
    live position correctly but never called _confirm_full_travel_resync(),
    so _position_confirmed_since_restart stayed False and the diagnostics
    history never recorded this transit, even though the blind had, in
    fact, just completed a full, verified close.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 0),
    )
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 5
    cover._target_position = 0
    cover._move_start_position = 100
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    # Set right after a Home Assistant restart, exactly like
    # async_close_cover's own logic - see _waiting_for_full_travel_resync's
    # own tests above for what this gates.
    cover._full_travel_resync_direction = "closing"

    await cover._async_position_update_loop()

    assert cover._position_confirmed_since_restart is True
    assert cover._full_travel_resync_direction is None
    assert cover._move_start_report_pending is False
    # Found in review: _confirm_full_travel_resync() must not keep
    # crediting whatever started the move for its own elapsed-time
    # conclusion.
    assert cover._position_source_kind == "time estimate"
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=100,
        new_position=0,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="estimated from full travel",
    )
    assert cover._attr_is_closing is False


async def test_confirm_full_travel_resync_marks_confirmed_even_unarmed(
    hass: HomeAssistant,
) -> None:
    """Must mark confirmed even when _full_travel_resync_direction is unarmed.

    A set_cover_position(0)/(100) call never arms
    _full_travel_resync_direction in the first place (see
    async_close_cover's/async_open_cover's own ternary, gated on
    self._target_position is None, which a set_cover_position() leg's
    own _preserve_target=True never leaves true) - so in real
    production code, reaching the endstop this way always calls
    _confirm_full_travel_resync() with that attribute still None, never
    "closing"/"opening". If the mismatch made the whole call a no-op,
    self._position_confirmed_since_restart would stay False forever if
    the first interaction after a restart happened to be a
    set_cover_position() call instead of a plain open/close - the same
    problem on both open and close since async_open_cover()'s own
    ternary is the identical mirror of async_close_cover()'s.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    assert cover._position_confirmed_since_restart is False
    assert cover._full_travel_resync_direction is None
    cover._move_start_position = 30

    cover._confirm_full_travel_resync("closing", 0)

    assert cover._position_confirmed_since_restart is True
    # Nothing was actually pending, so there is nothing to clear and no
    # special "estimated from full travel" diagnostic to record either -
    # only the flag itself changes.
    assert cover._full_travel_resync_direction is None
    api.record_position_update.assert_not_called()


async def test_confirm_full_travel_resync_leaves_a_different_pending_direction_alone(
    hass: HomeAssistant,
) -> None:
    """Confirming one direction must still not cancel a genuinely
    different, still-pending resync for the other direction - mirrors
    test_waiting_for_full_travel_resync_is_false_for_the_other_direction's
    own point, for this method instead of that one, now that this
    method's own early return no longer gates the confirmed flag too.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._full_travel_resync_direction = "opening"
    cover._move_start_position = 30

    cover._confirm_full_travel_resync("closing", 0)

    assert cover._position_confirmed_since_restart is True
    assert cover._full_travel_resync_direction == "opening"
    api.record_position_update.assert_not_called()


async def test_set_cover_position_to_an_endstop_confirms_position_after_a_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end version of the two tests above, through the real
    async_set_cover_position()/_async_position_update_loop() wiring
    rather than _confirm_full_travel_resync() called directly - proves
    the fix against the actual bug report, not just the helper method:
    a device whose first interaction after a restart is a
    set_cover_position(0) call (e.g. a dashboard's own position slider
    dragged all the way down, rather than the dedicated close button)
    must come out of it with self._position_confirmed_since_restart set,
    exactly as a plain close_cover() reaching the same endstop already
    does.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    assert cover._position_confirmed_since_restart is False
    cover._attr_current_cover_position = 30

    await cover.async_set_cover_position(**{ATTR_POSITION: 0})

    assert cover._target_position == 0
    assert cover._attr_is_closing is True
    # Never armed in the first place - see _confirm_full_travel_resync()'s
    # own docstring for why that is exactly the gap this test closes.
    assert cover._full_travel_resync_direction is None

    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 0),
    )
    # _start_position_tracking() was mocked out above, exactly like the
    # other async_set_cover_position() tests above - this call stands in
    # for the real background task it would otherwise have spawned.
    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position == 0
    assert cover._position_confirmed_since_restart is True
    assert cover._attr_is_closing is False
    # Found in review: the explicit-target-reached branch must not keep
    # crediting the set_cover_position() call itself for this later,
    # independent, loop-determined conclusion.
    assert cover._position_source_kind == "time estimate"


async def test_set_cover_position_to_an_endstop_also_confirms_when_opening(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirror of the test above, for the opening side.

    async_open_cover()'s ternary is the identical mirror of
    async_close_cover()'s (see _confirm_full_travel_resync()'s own
    docstring), differing only in the "opening"/"closing" string
    literal, but this gives the opening side its own direct,
    end-to-end proof rather than resting on that symmetry argument
    alone.
    """

    async def instant_sleep(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", instant_sleep)
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    assert cover._position_confirmed_since_restart is False
    cover._attr_current_cover_position = 70

    await cover.async_set_cover_position(**{ATTR_POSITION: 100})

    assert cover._target_position == 100
    assert cover._attr_is_opening is True
    # Never armed in the first place - same reason as the closing-side
    # test above, mirrored: async_open_cover()'s own ternary is gated on
    # self._target_position is None exactly like async_close_cover()'s,
    # and async_set_cover_position() already set it to 100 beforehand.
    assert cover._full_travel_resync_direction is None

    monkeypatch.setattr(
        cover,
        "_update_position",
        lambda: setattr(cover, "_attr_current_cover_position", 100),
    )
    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position == 100
    assert cover._position_confirmed_since_restart is True
    assert cover._attr_is_opening is False
    # Mirrors the closing-side test's own identical assertion above.
    assert cover._position_source_kind == "time estimate"


# ---------------------------------------------------------------------------
# _update_position(): the elapsed-time position estimate itself.
#
# The stick has no return channel from the motor - it never learns the
# shutter's real position while moving. Every position shown in Home
# Assistant while a move is in progress is this calculation: elapsed time
# since the move started, divided by the configured (or default) travel
# time for that direction, applied to the position the move started from.
# This is the actual core logic the UI's "live" position during a move is
# built on, so it gets its own direct tests with controlled elapsed time,
# not just indirectly through the loop tests above (which replace this
# method with a stub).
# ---------------------------------------------------------------------------


async def test_update_position_estimates_opening_progress_from_elapsed_time(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_is_opening = True
    cover._move_start_time = clock()
    cover._move_start_position = 0

    clock.advance(5.0)  # a quarter of the 20s open travel time
    cover._update_position()

    assert cover._attr_current_cover_position == 25
    assert cover._attr_is_closed is False


async def test_update_position_estimates_closing_progress_from_elapsed_time(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._attr_is_closing = True
    cover._move_start_time = clock()
    cover._move_start_position = 100

    clock.advance(5.0)  # half of the 10s close travel time
    cover._update_position()

    assert cover._attr_current_cover_position == 50


async def test_update_position_as_of_overrides_what_now_means(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """as_of lets a caller compute the estimate for an earlier moment than
    the real current time.monotonic() - see async_stop_cover()'s own
    docstring for why it is the one caller that actually needs this.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._attr_is_closing = True
    cover._move_start_time = clock()
    cover._move_start_position = 100

    clock.advance(8.0)

    # Real "now" (8.0s elapsed) would give 20; as_of asks for 3.0s, giving 70.
    cover._update_position(as_of=clock() - 5.0)

    assert cover._attr_current_cover_position == 70


async def test_update_position_holds_at_start_during_the_transmit_dead_time(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A _move_start_time pushed into the future must not run the position
    estimate backwards past the start position.

    Neither async_open_cover() nor async_close_cover() constructs this
    scenario any more (pushing _move_start_time into the future froze
    the reported position at the start of every move, a user-visible
    regression - see both call sites' own comments), but
    _update_position()'s own max(0.0, ...) clamp - the actual thing
    under test here - is left in place as a defensive guard, so this
    test builds the scenario directly instead: while time.monotonic() has
    not yet reached a (here, manually set) pushed-forward _move_start_
    time, elapsed_time would otherwise go negative and run total_
    position_change backwards past _move_start_position - the clamp
    holds the estimate exactly at the start position instead, and the
    position resumes its ordinary ramp, from that same start position,
    once real time catches up to it.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_is_opening = True
    cover._move_start_position = 0
    cover._move_start_time = clock() + STOP_COMMAND_LATENCY_SECONDS

    clock.advance(STOP_COMMAND_LATENCY_SECONDS - 0.2)  # still inside the dead time
    cover._update_position()

    assert cover._attr_current_cover_position == 0

    clock.advance(0.2 + 5.0)  # past the dead time, then a quarter of the 20s travel
    cover._update_position()

    assert cover._attr_current_cover_position == 25


async def test_update_position_clamps_overshoot_to_the_travel_limits(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Elapsed time past the travel time must clamp to 0/100, never overshoot.

    This is what makes it safe for the tracking loop to rely on this method
    alone to detect "fully closed"/"fully open" (see the loop tests below) -
    an estimate of -8% or 107% would break that comparison.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._attr_is_closing = True
    cover._move_start_time = clock()
    cover._move_start_position = 20

    clock.advance(60.0)  # far past the 10s close travel time
    cover._update_position()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_update_position_caps_a_closing_estimate_at_an_intermediate_target(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The estimate must not count past an active intermediate target.

    Unlike a plain full close (clamped at the real 0/100 travel limits,
    see the test above), an intermediate set_cover_position() target has
    no endstop of its own - only this estimate and the loop's own
    explicit stop command confirm it. Without this cap, any delay before
    that stop is confirmed (a resend, say) let the estimate keep
    counting past the target, each tick re-recording a position further
    from reality than the blind - which had already stopped - actually
    was: reported directly against a real set_cover_position(93) run
    whose Entwicklerwerkzeuge (Home Assistant's Developer Tools) page kept
    counting down well past the target before finally correcting itself
    once the stop confirmed.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 10.0})
    cover._attr_is_closing = True
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = 40

    clock.advance(8.0)  # would estimate 20% without the cap - past the 40% target
    cover._update_position()

    assert cover._attr_current_cover_position == 40


async def test_update_position_caps_an_opening_estimate_at_an_intermediate_target(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors the closing test above for the opening direction."""
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 10.0})
    cover._attr_is_opening = True
    cover._move_start_time = clock()
    cover._move_start_position = 0
    cover._target_position = 60

    clock.advance(8.0)  # would estimate 80% without the cap - past the 60% target
    cover._update_position()

    assert cover._attr_current_cover_position == 60


async def test_update_position_is_a_noop_without_a_move_in_progress(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No _move_start_time means no move is tracked - nothing to estimate."""
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 42
    cover._move_start_time = None
    cover._move_start_position = None

    assert cover._update_position() is False
    assert cover._attr_current_cover_position == 42


async def test_update_position_returns_true_when_the_position_actually_changes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression - read by _async_position_update_loop()'s own fallthrough
    tick to decide whether Home Assistant needs a fresh state write this
    tick at all (see that loop's own comment). Reuses test_update_
    position_estimates_opening_progress_from_elapsed_time's own scenario,
    a real, unambiguous change (0% -> 25%).
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_is_opening = True
    cover._move_start_time = clock()
    cover._move_start_position = 0

    clock.advance(5.0)  # a quarter of the 20s open travel time

    assert cover._update_position() is True
    assert cover._attr_current_cover_position == 25


async def test_update_position_returns_false_when_the_position_does_not_change(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tick too short to cross even one whole percent leaves the
    truncated, reported position exactly as it was - must report no
    change, not a change to the same value.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 1_000.0})
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 0
    cover._move_start_time = clock()
    cover._move_start_position = 0

    clock.advance(0.2)  # 0.02% of the 1000s open travel time - rounds to 0

    assert cover._update_position() is False
    assert cover._attr_current_cover_position == 0


async def test_update_position_returns_false_when_neither_opening_nor_closing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defensive else-branch (_move_start_time/_move_start_position are
    set, but _attr_is_opening/_attr_is_closing somehow are not) must
    report no change either - mirrors the no-move-in-progress case above,
    for the other early return.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._attr_current_cover_position = 42
    cover._move_start_time = clock()
    cover._move_start_position = 42

    clock.advance(5.0)

    assert cover._update_position() is False
    assert cover._attr_current_cover_position == 42


# ---------------------------------------------------------------------------
# _async_position_update_loop(): the two branches reached purely by elapsed
# time with no explicit _target_position - a plain async_open_cover() or
# async_close_cover() all the way to an end stop, as opposed to a partial
# set_cover_position() target (already covered above) or an explicit 0/100
# target (also already covered above). These use the loop's own real
# _update_position() (not stubbed), advancing a fake clock each time the
# loop's asyncio.sleep() is awaited, so the loop actually runs its own
# elapsed-time math to termination exactly as it would in production.
# ---------------------------------------------------------------------------


async def test_position_loop_detects_fully_closed_by_elapsed_time_alone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    async def advancing_sleep(seconds: float, *_a: object, **_kw: object) -> None:
        clock.advance(seconds)

    monkeypatch.setattr(asyncio, "sleep", advancing_sleep)
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 1.0})
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True
    assert cover._attr_is_closing is False
    # Untested flag-reset site found in review (T2): the normal (not
    # guessed/toggled) full-travel-to-endstop branch must clear these
    # too, the same as every other move conclusion.
    assert cover._move_start_time is None
    assert cover._move_start_position is None
    # Found in review: this conclusion is the tracking loop's own
    # elapsed-time determination, not a fresh command or device echo -
    # must not keep crediting whatever started the move (here, nothing
    # at all, since _position_source_kind was never set by this test).
    assert cover._position_source_kind == "time estimate"
    # Reaching 0/100 by elapsed time alone relies on the motor's own
    # end-stop, same as an explicit target of exactly 0/100 - no active
    # stop command is sent for either.
    api.control_blind.assert_not_awaited()


async def test_position_loop_detects_fully_open_by_elapsed_time_alone(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    async def advancing_sleep(seconds: float, *_a: object, **_kw: object) -> None:
        clock.advance(seconds)

    monkeypatch.setattr(asyncio, "sleep", advancing_sleep)
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 1.0})
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 0
    cover._move_start_time = clock()
    cover._move_start_position = 0
    cover._target_position = None

    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False
    assert cover._attr_is_opening is False
    # Untested flag-reset site found in review (T2): mirrors the closing
    # case above, for the opening->100 branch.
    assert cover._move_start_time is None
    assert cover._move_start_position is None
    # Mirrors the closing->0 branch's own identical assertion above.
    assert cover._position_source_kind == "time estimate"
    api.control_blind.assert_not_awaited()


async def test_position_loop_reaching_zero_while_guessed_falls_back_to_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_position_loop_detects_fully_closed_by_elapsed_time_alone,
    but for a session _handle_secondary_activity() started as an
    unconfirmed guess (see self._position_tracking_is_guessed's own comment
    in __init__): elapsed time alone reaching 0% must never be trusted as a
    real endstop confirmation for a direction nothing has actually
    confirmed, unlike the identical timing for a primary-confirmed move
    just above - falls back to unknown instead, and must never persist as
    this blind's own CONF_LAST_CONFIRMED_POSITION backup.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    async def advancing_sleep(seconds: float, *_a: object, **_kw: object) -> None:
        clock.advance(seconds)

    monkeypatch.setattr(asyncio, "sleep", advancing_sleep)
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 1.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._position_tracking_is_guessed = True
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    cover._target_position = None

    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None
    assert cover._attr_is_closing is False
    assert cover._position_tracking_is_guessed is False
    # Consumed like any other unconfirmed conclusion (found in review,
    # W3/mutation testing) - a later, unrelated report must not show this
    # never-confirmed move's own stale start.
    assert cover._move_start_report_pending is False
    # Found in review: mirrors the status string, the same self-labelling
    # convention "unconfirmed - backstop exhausted"/"unconfirmed -
    # position update loop timed out" already use - was missing here, so
    # the diagnostics "Quelle" field kept crediting whatever started the
    # move for a guess nothing ever actually confirmed.
    assert cover._position_source_kind == "unconfirmed - direction toggled"
    cover._persist_last_confirmed_position.assert_not_called()


async def test_position_loop_reaching_full_open_while_guessed_falls_back_to_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_position_loop_reaching_zero_while_guessed_falls_back_to_
    unknown for the opposite direction - the same symmetry
    test_position_loop_detects_fully_closed/open_by_elapsed_time_alone
    already have for the confirmed case.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)

    async def advancing_sleep(seconds: float, *_a: object, **_kw: object) -> None:
        clock.advance(seconds)

    monkeypatch.setattr(asyncio, "sleep", advancing_sleep)
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 1.0})
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._position_tracking_is_guessed = True
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 0
    cover._move_start_time = clock()
    cover._move_start_position = 0
    cover._last_known_move_start_position = 0
    cover._move_start_report_pending = True
    cover._target_position = None

    await cover._async_position_update_loop()

    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None
    assert cover._attr_is_opening is False
    assert cover._position_tracking_is_guessed is False
    # Consumed like any other unconfirmed conclusion (found in review,
    # W3/mutation testing) - a later, unrelated report must not show this
    # never-confirmed move's own stale start.
    assert cover._move_start_report_pending is False
    # Mirrors the closing->0 branch's own identical assertion above.
    assert cover._position_source_kind == "unconfirmed - direction toggled"
    cover._persist_last_confirmed_position.assert_not_called()


async def test_position_loop_writes_ha_state_only_when_position_actually_changed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression - the previous fixed-schedule version (every 5th tick,
    ~1s, regardless of whether anything had actually changed) is replaced
    by writing Home Assistant state exactly when self._update_position()
    reports the position actually changed (see that method's own
    docstring and this loop's own comment for the full reasoning).

    The scripted advances below (not the real, constant 0.2s every actual
    tick would pass) land cumulative elapsed time on exact whole-percent
    boundaries for a 100s close travel time, deliberately avoiding
    floating-point boundary noise near a `.0`/`.5` split: 1%/2%/3% on
    ticks 1/3/6 (each a genuine change, since 100/99/98/97 are all
    distinct), unmoved on ticks 2/4/5 (the clock simply does not advance
    at all on those, leaving the exact same elapsed time - and so the
    exact same truncated position - in place). A state write is expected
    on exactly the three changed ticks - not once at a fixed tick 5
    regardless, which this same schedule would have landed on a tick
    where nothing had actually changed at all.

    Runs the loop as its own task and stops it by cancellation once the
    sixth scripted tick's own body has run, rather than having a seventh
    asyncio.sleep() call raise _LoopKeptRunning the way every other test
    in this suite ends an otherwise-endless loop: unlike those other
    tests, which always raise it from a separately,
    naturally bounded mock (an API call's own side_effect, say) while
    asyncio.sleep() itself is stubbed with something unconditionally safe,
    this test's own scripted_sleep() was the one place in the whole suite
    that raised _LoopKeptRunning *from* the monkeypatched asyncio.sleep()
    itself. That keeps raising for *any* later call to it too, not only a
    theoretical seventh tick - including one made by unrelated teardown
    machinery still running while this test's own monkeypatch was still
    in effect - which surfaced as a teardown error with a 920-second
    "slow task" warning (itself just time.monotonic() being monkeypatched
    too, confusing asyncio's own duration bookkeeping - harmless noise,
    not the actual failure) rather than a passing test. scripted_sleep()
    now instead falls through to the real asyncio.sleep() (captured below,
    before monkeypatching, as real_sleep) for any call beyond the six
    scripted ticks, which is always safe to call however many more times -
    this test's own polling loop just below uses that same real_sleep()
    to wait for the sixth tick's body without needing it itself.
    """
    clock = _FakeClock(1_000.0)
    # One entry consumed per asyncio.sleep() call below, in order - not
    # the real, constant 0.2s each one actually requests (see this test's
    # own docstring for why).
    advances = [1.0, 0.0, 1.0, 0.0, 0.0, 1.0]
    tick_count = 0
    real_sleep = asyncio.sleep

    async def scripted_sleep(delay: float, *args: object, **kwargs: object) -> None:
        nonlocal tick_count
        if tick_count < len(advances):
            clock.advance(advances[tick_count])
            tick_count += 1
            return
        # Beyond the six scripted ticks - see this test's own docstring
        # for why this falls through to the real sleep instead of raising.
        await real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", scripted_sleep)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 100.0})
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None

    task = asyncio.ensure_future(cover._async_position_update_loop())
    # Each of the six scripted ticks above runs its own loop body fully
    # synchronously once asyncio.sleep() returns (no further await until
    # the next tick's own sleep call) - so by the time tick_count actually
    # reaches len(advances), the sixth tick's own body (the one this test
    # asserts on) is already done, however many real_sleep(0) rounds that
    # takes to observe from out here.
    while tick_count < len(advances):
        await real_sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert cover._attr_current_cover_position == 97
    assert cover.async_write_ha_state.call_count == 3  # type: ignore[attr-defined]


async def test_waiting_for_full_travel_resync_holds_until_the_full_travel_time_elapses(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_waiting_for_full_travel_resync() is the loop's gate against declaring
    "fully closed/open" too early after a restart.

    Set right after Home Assistant restarts (see async_open_cover's/
    async_close_cover's own _full_travel_resync_direction logic), it means
    this move's elapsed time must cover the *entire* configured travel time
    before an end stop reached by elapsed time alone is trusted - guarding
    against a stale/wrong _move_start_position restored from a previous run
    making the loop declare "fully closed" after only a fraction of the
    real travel. Tested directly against this pure gate rather than by
    running the full loop, which would make the same point far less
    directly and at the mercy of the mocked loop's own scheduling.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 2.0})
    cover._move_start_time = clock()
    cover._full_travel_resync_direction = "closing"

    clock.advance(1.0)  # half of the 2s close travel time
    assert cover._waiting_for_full_travel_resync("closing") is True

    clock.advance(1.5)  # 2.5s total, past the 2s close travel time
    assert cover._waiting_for_full_travel_resync("closing") is False


async def test_waiting_for_full_travel_resync_is_false_for_the_other_direction(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resync pending for one direction must not gate the other.

    E.g. a close that was interrupted and immediately reopened must not
    have its still-pending close-resync flag block the open side's own
    "fully open" detection.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 2.0})
    cover._move_start_time = clock()
    cover._full_travel_resync_direction = "closing"

    assert cover._waiting_for_full_travel_resync("opening") is False


# ---------------------------------------------------------------------------
# _handle_event(): reacting to a device-activity signal picked up from the
# original remote's own RF identity (status discovery/calibration), which
# is how this integration learns a move is happening at all - the stick
# cannot ask the motor directly. This is the other half of the "no
# bidirectional feedback" story: _update_position() estimates *while*
# moving, _handle_event() is what starts and stops that estimate in the
# first place in response to that overheard activity.
# ---------------------------------------------------------------------------


async def test_handle_event_started_moving_up_sets_opening_and_starts_tracking(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 30

    cover._handle_event(EVENT_STARTED_MOVING_UP)

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._move_start_position == 30
    cover._start_position_tracking.assert_called_once_with()


async def test_handle_event_started_moving_down_sets_closing_and_starts_tracking(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 70

    cover._handle_event(EVENT_STARTED_MOVING_DOWN)

    assert cover._attr_is_closing is True
    assert cover._attr_is_opening is False
    cover._start_position_tracking.assert_called_once_with()


async def test_handle_event_started_moving_from_unknown_position_anchors_to_zero(
    hass: HomeAssistant,
) -> None:
    """A move-start echo arriving while position is still None (e.g. right
    after a restart with nothing restored - see async_added_to_hass()'s own
    comment on why that can now happen) must not leave _move_start_position
    None too: _update_position() refuses to track from a None baseline (its
    own first guard), which would silently freeze tracking at "unknown"
    forever, even once the blind is plainly moving. Mirrors async_open_
    cover()'s/async_close_cover()'s identical guard for the same unknown
    starting state on a Home Assistant-issued command.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = None

    cover._handle_event(EVENT_STARTED_MOVING_UP)

    assert cover._attr_current_cover_position == 0
    assert cover._move_start_position == 0
    assert cover._attr_is_opening is True
    cover._start_position_tracking.assert_called_once_with()


async def test_handle_event_respects_invert_direction_for_the_physical_signal(
    hass: HomeAssistant,
) -> None:
    """A physical "moving up" signal on an inverted device is a logical close.

    Some Schellenberg motors are wired/oriented so the stick's "up" command
    physically closes rather than opens - invert_direction flips the
    logical meaning of commands sent (see async_open_cover/
    async_close_cover) and must equally flip the logical meaning of
    activity overheard from the original remote, or the UI would show the
    cover opening while it is actually closing.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, invert_direction=True)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    cover._handle_event(EVENT_STARTED_MOVING_UP)

    assert cover._attr_is_closing is True
    assert cover._attr_is_opening is False


async def test_handle_event_stopped_freezes_the_estimated_position(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20
    cover._target_position = 55  # an externally-interrupted set_position

    clock.advance(5.0)  # a quarter of the 20s open travel time: +25
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 45
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False


async def test_handle_event_stopped_uses_the_move_start_position_as_previous(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression, reported directly against a real diagnostics screenshot:
    a move that had genuinely traveled from 100% down to 83% still showed
    "Vorherige Position: 83%, Neue Position: 83%" in the copy-diagnostics
    text's "Details:" section. Diagnostics only ever keeps the single most
    recent record per device (api.get_last_position_update()), and the
    live loop's own intermediate per-percent ticks (_update_position(),
    called every 0.2s throughout the move) already overwrite that record
    on every whole-percent change - so by the time a STOPPED confirmation
    lands, self._attr_current_cover_position (what previous_position used
    to be read from) has almost always already settled on the same value
    this STOPPED confirmation's own _update_position() call then
    recomputes, making the one entry a person can actually see look like
    nothing happened even after a long, genuine move. Contrast
    test_handle_event_stopped_freezes_the_estimated_position above, which
    never diverges _attr_current_cover_position from _move_start_position
    in the first place and so could not have caught this.

    Now reads self._last_known_move_start_position instead - set once
    when the move actually began and - unlike self._move_start_position
    itself - never cleared again once the move concludes - so the one
    visible entry spans the whole move instead of just its last,
    already-settled instant.

    Also asserts direction="closing" rather than the old hardcoded "stop" -
    a second, unrelated fix reported against the same screenshot (see
    test_handle_event_stopped_reports_the_direction_that_was_executing
    below for that fix's own, dedicated coverage of both directions and
    its one fallback case).
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    # Mimics the live loop having already ticked the displayed position
    # down to its final value well before this STOPPED echo arrives - the
    # exact circumstance that made the bug invisible to a test that keeps
    # _attr_current_cover_position pinned to _move_start_position throughout.
    cover._attr_current_cover_position = 83
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(3.3)  # 16.5% of the 20s close travel time: 100 - 16.5 -> 83
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 83
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=100,
        new_position=83,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )


async def test_handle_event_stopped_reports_the_direction_that_was_executing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression, reported alongside the previous_position fix above
    against the same real diagnostics screenshot: an ordinary,
    single-direction stop showed "Richtung: Stopp" (direction: stop) -
    true in the sense that the blind had indeed just stopped, but less
    informative than it could be, since the blind had in fact just been
    doing one specific thing (closing, here) right up until this STOPPED
    landed. direction="stop" used to be a hardcoded literal in this
    branch, unconditional regardless of which way the blind had actually
    been moving.

    Now reports "opening"/"closing" instead, captured from
    self._attr_is_opening/self._attr_is_closing just before this same
    branch clears both to False further below (see
    _apply_decoded_event()'s own docstring). Covers the closing
    direction here;
    test_handle_event_stopped_reports_opening_as_the_executed_direction
    below mirrors it for opening, and
    test_handle_event_stopped_falls_back_to_stop_label_when_idle covers
    the one case where neither flag is actually set at this point.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 50
    cover._move_start_time = clock()
    cover._move_start_position = 50
    cover._target_position = None  # a remote/electric strap-winder-driven move

    cover._handle_event(EVENT_STOPPED)

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )


async def test_handle_event_stopped_reports_opening_as_the_executed_direction(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors the closing case in
    test_handle_event_stopped_reports_the_direction_that_was_executing
    above for the opening direction.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 50
    cover._move_start_time = clock()
    cover._move_start_position = 50
    cover._target_position = None

    cover._handle_event(EVENT_STOPPED)

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="opening",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )


async def test_handle_event_stopped_falls_back_to_stop_label_when_idle(
    hass: HomeAssistant,
) -> None:
    """The "stop" label is kept for the one case where neither direction
    flag is actually set here: a stray or redundant STOPPED landing with
    no move in progress to report a direction for (see
    _apply_decoded_event()'s own docstring) - self._move_start_position is
    also None in this same case, so previous_position falls back to
    self._attr_current_cover_position too (see the fix just above).
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50

    cover._handle_event(EVENT_STOPPED)

    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=50,
        new_position=50,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )


async def test_handle_event_stopped_after_backstop_exhaustion_does_not_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A late STOPPED after the backstop gave up must not break log formatting.

    Once the backstop branch in _async_position_update_loop() sets
    self._attr_current_cover_position to None (see
    AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS's own exhaustion branch),
    nothing stops a real, late STOPPED confirmation from the stick
    itself arriving afterwards - the backstop giving up does not mean
    the motor stopped trying to answer. Formatting that None straight
    into "%d%%" would raise inside the logging module's own lazy
    formatting (record.getMessage()), normally caught by a handler's
    own handleError() rather than propagating, turning exactly the
    event this handler most needs to report cleanly into a confusing
    traceback instead. Checked here by calling getMessage() directly,
    the same way a handler's own formatting would, rather than relying
    on whichever error-swallowing behaviour caplog's own handler
    happens to have.
    """
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.cover")
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    # Mirrors exactly what the backstop-exhaustion branch itself leaves
    # behind (see _async_position_update_loop()'s own code) - position
    # genuinely unknown, no move tracked any more.
    cover._attr_current_cover_position = None
    cover._attr_is_closed = None
    cover._attr_is_opening = False
    cover._attr_is_closing = False
    cover._move_start_time = None
    cover._move_start_position = None
    cover._target_position = None

    cover._handle_event(EVENT_STOPPED)

    stopped_messages = [
        record.getMessage() for record in caplog.records if "STOPPED" in record.msg
    ]
    assert stopped_messages
    assert "unknown" in stopped_messages[0]
    # A STOPPED echo must not snap to the stale target - see _handle_event's
    # own comment: the blind was interrupted externally (e.g. the physical
    # remote), so the commanded target was never actually reached.
    assert cover._target_position is None
    cover._stop_position_tracking.assert_called_once_with()


async def test_handle_event_stopped_cancels_any_pending_move_for_this_device(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every STOPPED echo cancels a pending move/resend for this device_id,
    not only one this entity's own async_stop_cover() or the auto-stop-
    at-target loop issued.

    Closes the one source control_blind_with_retry()'s own cancellation
    check (see MOVE_COMMAND_EXTRA_RESENDS's own comment in const.py)
    cannot see on its own: a stop pressed directly on the physical remote
    or an electric strap winder's own local buttons, which never calls
    cancel_pending_move() itself since it never goes through this
    integration's own command path. cancel_pending_move() is a no-op
    without a move actually in progress for this device_id (see its own
    docstring) - this only proves _handle_event() calls it unconditionally,
    the same way async_stop_cover()'s own identical first line does.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20

    cover._handle_event(EVENT_STOPPED)

    api.cancel_pending_move.assert_called_once_with(
        cover._command_device_id, cover._command_enum
    )


async def test_handle_event_stopped_does_not_cancel_a_command_already_in_flight(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (N2, found in review): a STOPPED echo must not cancel a
    brand new command for this same device that is already in flight
    (self._command_in_flight) when this echo lands.

    Unlike async_stop_cover()'s own identical-looking first line, this
    STOPPED echo is only ever a late confirmation of an OLDER stop
    already concluded - never a new stop request of its own - so while a
    new command for this same device is already running (measured in
    review at 1.6-1.7s after its own stop in this integration's own real
    logs), this echo cannot be confirming it and must not cancel it
    either. Mirrors test_handle_event_stopped_cancels_any_pending_move_
    for_this_device above, which covers the opposite (not in flight) case.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20
    cover._command_in_flight = True

    cover._handle_event(EVENT_STOPPED)

    api.cancel_pending_move.assert_not_called()


async def test_handle_event_stopped_snaps_a_near_zero_targetless_close_to_zero(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NEAR_END_STOP_SNAP_TOLERANCE_PERCENT: calibration drift vs a real stop.

    The motor's own physical end stop does not line up exactly with
    elapsed time crossing 0% once calibration's own travel_time is an
    approximation of the real motor's, which it necessarily always is -
    so closing a blind all the way via its remote can leave the estimate
    at a couple of percent instead of 0%, every time, regardless of how
    directly/quickly it was driven down. An untargeted move
    (_target_position already None, as every remote/
    wall-switch/electric strap-winder-driven move always is - see EVENT_STARTED_
    MOVING_DOWN's own handling) landing this close to the edge it was
    already heading toward is this drift, not a deliberate mid-travel
    stop - contrast test_handle_event_stopped_freezes_the_estimated_
    position above, which proves a genuine mid-travel stop (far from
    either edge, with a target still set) is correctly left exactly at
    the raw estimate, un-snapped.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s close travel time: estimate lands
    # at ~2% (1% once _update_position()'s int() truncates the
    # binary-float result of 19.6/20.0*100 - either way, within tolerance)
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_handle_event_stopped_snaps_a_near_full_targetless_open_to_100(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_handle_event_stopped_snaps_a_near_zero_targetless_close_to_
    zero above, for the opening/98% side of the same drift.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 0
    cover._move_start_time = clock()
    cover._move_start_position = 0
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s open travel time: estimate lands at 98%
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False


async def test_handle_event_stopped_snaps_a_near_full_open_started_mid_travel(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NEAR_END_STOP_SNAP_TOLERANCE_PERCENT no longer also requires the
    move to have *started* near the opposite edge - see its own comment in
    const.py for the direct real-world report this relaxation fixed: an
    electric strap winder's own up button driven from 68% (nowhere near
    the opposite edge, 0%) ran the motor to its actual physical end stop,
    but the dashboard settled at 98%, not 100%. Starting at 20% here and
    landing at 98% now snaps to 100% too, the same as test_handle_event_
    stopped_snaps_a_near_full_targetless_open_to_100 above - which starts
    at 0% - already did before this fix.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20  # nowhere near the opposite edge (0%)
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(15.6)  # (98 - 20) / 100 * 20s: estimate lands at 98%
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False


async def test_handle_event_stopped_snaps_a_near_zero_close_started_mid_travel(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_handle_event_stopped_snaps_a_near_full_open_started_
    mid_travel above for the closing/near-zero side. Starting at 80%
    (nowhere near the opposite edge, 100%) and landing at ~1% now snaps to
    0% too.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 80
    cover._move_start_time = clock()
    cover._move_start_position = 80  # nowhere near the opposite edge (100%)
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(15.6)  # (80 - 2) / 100 * 20s: estimate lands at ~2%
    # (1%, not 2%, once int() truncates the actual binary-float result -
    # see the sibling snap-to-zero test's own comment above)
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_handle_event_stopped_mid_travel_does_not_persist_as_confirmed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression guard for a bug an independent review caught before
    v1.6.0 shipped: a mid-travel STOPPED (the common case - any remote/
    wall-switch/electric strap-winder stop that doesn't land near an edge) only ever
    has _update_position()'s raw elapsed-time estimate to report, so it
    must not durably persist as this blind's own CONF_LAST_CONFIRMED_
    POSITION backup (see that constant's own comment in const.py) -
    contrast test_handle_event_stopped_snapped_to_endstop_persists_as_
    confirmed below, where an actual endstop snap correctly does persist.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20
    cover._target_position = 55  # an externally-interrupted set_position

    clock.advance(5.0)  # a quarter of the 20s open travel time: +25
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 45
    cover._persist_last_confirmed_position.assert_not_called()


async def test_handle_event_stopped_snapped_to_endstop_persists_as_confirmed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirrors test_handle_event_stopped_mid_travel_does_not_persist_as_
    confirmed above: here the move actually does snap to an exact endstop
    (see test_handle_event_stopped_snaps_a_near_zero_targetless_close_to_
    zero), so it is a genuine confirmation and must persist.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 100
    cover._move_start_time = clock()
    cover._move_start_position = 100
    cover._target_position = None  # a remote/electric strap-winder-driven move

    clock.advance(19.6)  # 98% of the 20s close travel time: snaps to 0
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 0
    cover._persist_last_confirmed_position.assert_called_once_with(0)


async def test_handle_event_stopped_while_guessed_falls_back_to_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A third case alongside the mid-travel/snapped pair above: here the
    session being stopped was never actually confirmed in the first place
    - _handle_secondary_activity()'s own toggle guess, never taken over by
    a real echo (see self._position_tracking_is_guessed's own comment in
    __init__) - so a real STOPPED landing now can trust neither the snap-
    to-endstop logic nor a durable write, regardless of where the elapsed-
    time estimate happens to land. Falls back to unknown instead, the same
    as every other never-confirmed ending in this module.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._position_tracking_is_guessed = True
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 42
    cover._move_start_time = clock()
    cover._move_start_position = 42
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    cover._target_position = None

    clock.advance(19.6)  # 98% of the 20s close travel time: would
    # otherwise snap to 0, exactly like the confirmed-direction test above
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    assert cover._position_tracking_is_guessed is False
    # Consumed like any other unconfirmed conclusion (found in review,
    # W3/mutation testing) - else a later, unrelated report would still
    # show this never-confirmed move's own stale start.
    assert cover._move_start_report_pending is False
    cover._persist_last_confirmed_position.assert_not_called()
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=42,
        new_position=None,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="unconfirmed - direction toggled",
    )


async def test_handle_event_stopped_skips_a_redundant_repeat_confirmation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for a real-world log: a remote resending its own STOP
    frame for as long as its button stays held (or the primary identity's
    own delayed echo of a stop a secondary identity already confirmed)
    kept overwriting the one visible diagnostics record with a content-
    free "previous == new" copy of itself, hiding the real, already-
    correctly-reported "100 -> 84" transition behind whichever repeat
    happened to land last.

    The first STOPPED genuinely confirms the move (previous_position taken
    from self._last_known_move_start_position, same as test_handle_event_
    stopped_while_guessed_falls_back_to_unknown's own setup) and must
    still record normally. A second, repeated STOPPED landing afterwards,
    with nothing having moved since, must not record again - contrast
    test_handle_event_stopped_mid_travel_does_not_persist_as_confirmed
    above, where a single STOPPED still always records, just without
    persisting durably.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = True
    cover._attr_current_cover_position = 84
    cover._move_start_time = clock()
    cover._move_start_position = 84
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    cover._target_position = None  # a remote-driven, untargeted close

    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 84
    assert cover._move_start_report_pending is False
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=100,
        new_position=84,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )

    # The remote's own repeated STOP frame, same device/enum, nothing
    # having moved in between - exactly as seen in the real log this
    # guards against.
    api.record_position_update.reset_mock()
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 84
    api.record_position_update.assert_not_called()


async def test_handle_event_stopped_still_shows_the_real_start_after_a_loop_conclusion(
    hass: HomeAssistant,
) -> None:
    """The documented "Known remaining gap" (2): a plain, un-commanded
    open/close reaching its endstop by elapsed time alone - no device
    confirmation yet, just the position-tracking loop's own estimate -
    followed later by this same move's first genuine device echo, must
    still show the real "100 -> 84" transition, not a content-free
    "84 -> 84" copy and not be silently skipped either.

    Before this fix, self._position_source_kind was not part of
    move_conclusion_already_reported's own condition, so a loop-only
    conclusion (self._position_source_kind == "time estimate", set by
    _async_position_update_loop()'s own fix for the stale-source-label
    bug) looked exactly like an already-DEVICE-confirmed one: this STOPPED
    would have been wrongly treated as a redundant repeat (either skipped
    outright, or - worse - recorded with previous_position already
    collapsed to the live position instead of the move's real start).

    Setup mirrors what the loop's own target/endstop-reached branches
    leave behind once they conclude a move on their own: tracking already
    stopped (self._move_start_time is None), self._move_start_report_
    pending already consumed (False), but self._position_source_kind left
    at "time estimate" rather than a device confirmation kind -
    contrast test_handle_event_stopped_skips_a_redundant_repeat_
    confirmation above, where the *first* STOPPED call itself is what
    sets self._position_source_kind to a device kind before the second,
    truly redundant one arrives.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_closing = False  # already cleared by the loop's own conclusion
    cover._attr_current_cover_position = 84
    cover._move_start_time = None  # tracking already ended, same reason
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = False  # consumed by the loop, not a device
    cover._position_source_kind = "time estimate"
    cover._target_position = None

    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 84
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="stop",
        previous_position=100,
        new_position=84,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="confirmed",
    )

    # A genuinely redundant SECOND device confirmation afterward (self.
    # _position_source_kind is now "primary status", set by the STOPPED
    # above) must still be skipped exactly like the already-shipped case.
    api.record_position_update.reset_mock()
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 84
    api.record_position_update.assert_not_called()


async def test_handle_event_stopped_logs_the_recalculated_position(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression: the STOPPED info log must print the recalculated
    position, not a stale polling-tick snapshot.

    The "Device %s STOPPED (position: %d%%)" info log used to be emitted
    *before* _update_position() recalculated self._attr_current_cover_
    position for the elapsed time, so it always printed the position as
    of the last 0.2s polling tick (here, the move's unchanged starting
    position of 20%) instead of where _handle_event's own recalculation -
    the same one test_handle_event_stopped_freezes_the_estimated_position
    already proves lands on 45% - says the blind actually stopped. Purely
    a logging-field staleness: self._attr_current_cover_position itself,
    and the diagnostics history record_position_update() writes right
    after this log call, were never affected.
    """
    caplog.set_level(logging.INFO, logger="custom_components.schellenberg_usb.cover")
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20

    clock.advance(5.0)  # a quarter of the 20s open travel time: +25
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 45
    stopped_records = [
        record for record in caplog.records if "STOPPED" in record.message
    ]
    assert len(stopped_records) == 1
    # Before the fix this asserted "(position: 20%)" - the stale,
    # pre-recalculation value - and failed.
    assert "(position: 45%)" in stopped_records[0].message
    assert "(position: 20%)" not in stopped_records[0].message


@pytest.mark.parametrize(
    ("start_position", "elapsed", "expected"),
    [
        (2, 10.0, 0),  # within rounding distance of the bottom end stop
        (97, 10.0, 100),  # within rounding distance of the top end stop
    ],
)
async def test_handle_event_stopped_clamps_a_near_endstop_position(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    start_position: int,
    elapsed: float,
    expected: int,
) -> None:
    """A STOPPED right at an end stop must clamp to a clean 0/100.

    Without this, floating-point elapsed-time math could leave the cover
    reporting 99% as "open" or 1% as "closed" indefinitely after physically
    reaching an end stop, since nothing else would ever nudge it the rest
    of the way without a further command.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    opening = expected == 100
    device_data = {CONF_OPEN_TIME: 1.0} if opening else {CONF_CLOSE_TIME: 1.0}
    cover = _build_cover(hass, api, device_data=device_data)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = opening
    cover._attr_is_closing = not opening
    cover._attr_current_cover_position = start_position
    cover._move_start_time = clock()
    cover._move_start_position = start_position

    clock.advance(elapsed)  # far past the 1s travel time either way
    cover._handle_event(EVENT_STOPPED)

    assert cover._attr_current_cover_position == expected
    assert cover._attr_is_closed == (expected == 0)


async def test_handle_event_ignores_an_unrecognized_event(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 33
    cover._attr_is_opening = False
    cover._attr_is_closing = False

    cover._handle_event("some_future_event_type")

    assert cover._attr_current_cover_position == 33
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False


# ---------------------------------------------------------------------------
# _handle_secondary_activity(): a secondary status identity's own frame (an
# additional physical remote/wall-switch paired to the same motor, distinct
# from whichever identity is trusted as primary). Once _resolve_status_
# command() (api.py, "Issue #85") decodes this identity's own command byte
# too, the result is handled exactly like the primary identity's own echo -
# see _apply_decoded_event() and the five tests directly below: the fourth
# covers a held button's own repeated frames not rebasing the live estimate
# (_has_live_tracking_in_direction(), reused from async_open_cover()'s/
# async_close_cover()'s own redundant-resend handling), and the fifth
# covers that same check never mistaking a still-live, same-direction
# guess for one of those repeats. Only when that decode stays unresolved
# does this fall back to toggling the
# last REALLY confirmed direction and driving real elapsed-time tracking
# from the blind's own last known position - never a geometric guess, never
# surviving a restart; the tests further below cover that fallback. See
# the method's own docstring in cover.py for the full reasoning.
# ---------------------------------------------------------------------------


async def test_handle_secondary_activity_moving_up_delegates_to_a_confirmed_event(
    hass: HomeAssistant,
) -> None:
    """A secondary identity's frame that _resolve_status_command() DID
    decode (event is EVENT_STARTED_MOVING_UP, not an opaque literal like the
    toggle-guess tests below use) must be handled exactly like the primary
    status identity's own echo - see _apply_decoded_event(), shared by both
    - rather than falling into the toggle-guess path at all: a confirmed
    direction and position tracking from the first frame, never a guess
    later taken over.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 30
    assert cover._position_tracking_is_guessed is False

    cover._handle_secondary_activity(EVENT_STARTED_MOVING_UP)

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._last_confirmed_direction == "opening"
    assert cover._position_tracking_is_guessed is False
    assert cover._position_source_kind == "secondary identity activity"
    assert cover._position_update_source == (
        "secondary identity activity (reliably decoded) command "
        f"{EVENT_STARTED_MOVING_UP}"
    )
    cover._start_position_tracking.assert_called_once_with()


async def test_handle_secondary_activity_stopped_does_not_fall_back_to_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The regression this whole fix exists for: a real remote-button stop
    reported through a secondary identity must not leave the dashboard
    showing "Unbekannt". Mirrors test_handle_event_stopped_freezes_the_
    estimated_position, but through _handle_secondary_activity(): once
    _resolve_status_command() has decoded this frame too,
    _position_tracking_is_guessed is still False here (a move whose own
    STARTED_MOVING frame decoded would never have set it - see the test
    above), so _apply_decoded_event()'s EVENT_STOPPED branch never reaches
    its guessed-session fallback, unlike the old toggle-guess path that
    could still be caught mid-guess before a primary echo took over.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 20
    cover._move_start_time = clock()
    cover._move_start_position = 20
    cover._target_position = None
    assert cover._position_tracking_is_guessed is False

    clock.advance(5.0)  # a quarter of the 20s open travel time: +25
    cover._handle_secondary_activity(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 45
    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    assert cover._position_source_kind == "secondary identity activity"


async def test_handle_secondary_activity_full_remote_press_never_shows_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end version of the two tests above: both halves of one real
    remote-button press - the move-started frame and the later stop frame
    - arrive through the same secondary identity and both decode (see
    _resolve_status_command() in api.py). Confirms they actually compose:
    a move this integration never commanded itself still ends with a real,
    numeric position, never the guessed-and-then-wiped "Unbekannt" this fix
    was requested for.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_CLOSE_TIME: 20.0})
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 100

    cover._handle_secondary_activity(EVENT_STARTED_MOVING_DOWN)
    assert cover._attr_is_closing is True
    assert cover._position_tracking_is_guessed is False

    clock.advance(10.0)  # halfway through the 20s close travel time
    cover._handle_secondary_activity(EVENT_STOPPED)

    assert cover._attr_current_cover_position == 50
    assert cover._attr_current_cover_position is not None
    assert cover._attr_is_closing is False
    assert cover._attr_is_opening is False


async def test_handle_secondary_activity_repeated_moving_up_does_not_rebase_the_clock(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for a real-world report: a held remote button repeats its
    own already-decoded frame roughly every 0.1-0.15s (an 8-frame burst over
    ~0.9s was observed directly), and before this fix, every single repeat
    unconditionally re-based _move_start_time/_move_start_position to "now".
    Since repeats like these arrive faster than real elapsed time can
    accumulate past whatever int() truncates away in _update_position(), the
    live position estimate got stuck near its starting value for as long as
    the button stayed held (observed directly: 84% for roughly 1.2s during
    an up-press). _has_live_tracking_in_direction() - already used by
    async_open_cover()/async_close_cover() to recognise a redundant resend
    of an already-in-progress move - now protects this path too: once a
    frame's own direction is already reliably tracked, a repeat of it no
    longer rebases the baseline or restarts tracking, the same two things
    async_open_cover()/async_close_cover() already skip for their own
    redundant resends - everything else (direction, confirmed-direction,
    diagnostics) still updates exactly as before, unaffected by this fix.
    None of the seven repeats shift the first frame's own baseline any
    further, and the final stop position below is computed from that
    one baseline over the full, real 7.0s elapsed since the first frame
    actually arrived.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_OPEN_TIME: 20.0})
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50
    cover._target_position = None

    cover._handle_secondary_activity(EVENT_STARTED_MOVING_UP)
    assert cover._attr_is_opening is True
    assert cover._move_start_time == 1_000.0
    assert cover._move_start_position == 50
    # Stand-in for the live task _has_live_tracking_in_direction() checks
    # for - see its own unit tests further up this file.
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task

    for _ in range(7):
        clock.advance(0.12)
        cover._handle_secondary_activity(EVENT_STARTED_MOVING_UP)
        assert cover._move_start_time == 1_000.0
        assert cover._move_start_position == 50
    cover._start_position_tracking.assert_called_once_with()

    clock.advance(7.0 - 7 * 0.12)
    cover._handle_secondary_activity(EVENT_STOPPED)

    # 85: the first frame's own baseline's elapsed time is the full real
    # 7.0s above, i.e. 35% of this 20s open travel, added to the move's
    # own starting 50.
    assert cover._attr_current_cover_position == 85


async def test_handle_secondary_activity_confirms_same_direction_guess_unrebased(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: is_redundant_repeat (see the test above) must never
    mistake a live but still-unconfirmed guess for a redundant repeat of
    itself just because it already happens to point the same way a
    newly-decoded frame does - is_opening/is_closing and a live task alone
    are not enough, _has_live_tracking_in_direction()'s own pre-existing
    guess exclusion is what keeps this correct (see its own docstring).
    But that exclusion used to mean this reliably decoded confirmation of
    the *same* direction was then treated as a genuinely new move instead,
    rebasing _move_start_time/_move_start_position to this confirmation's
    own, later moment - losing however much distance the blind had
    actually (really) travelled under the guess before this echo arrived.
    _has_live_guessed_tracking_in_direction() now catches exactly this
    case, so the guess's own original baseline survives untouched. Mirrors
    test_handle_event_started_moving_takes_over_an_unconfirmed_guess, but
    for a decoded frame confirming the *same* direction the guess already
    toggled to, rather than the opposite one - the sub-case this fix's own
    new code actually changes, and so worth its own direct coverage.
    """
    clock = _FakeClock(1_000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "closing"
    cover._attr_current_cover_position = 42

    cover._handle_secondary_activity("irrelevant")  # guesses "opening"
    assert cover._attr_is_opening is True
    assert cover._position_tracking_is_guessed is True
    assert cover._move_start_position == 42
    assert cover._move_start_time == 1_000.0
    # Stand in for what _start_position_tracking() (mocked above) would
    # have left behind: a live task - without this, _has_live_guessed_
    # tracking_in_direction() would already be False on the task check
    # alone and this test would not actually exercise the fix at all.
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task

    # Real elapsed time passes under the guess before the primary
    # identity's own echo confirms the same direction the guess already
    # toggled to.
    clock.advance(3.0)
    cover._handle_secondary_activity(EVENT_STARTED_MOVING_UP)

    assert cover._attr_is_opening is True
    assert cover._position_tracking_is_guessed is False
    assert cover._last_confirmed_direction == "opening"
    # The whole point of the fix: the guess's own original baseline
    # survives this confirmation untouched, instead of being rebased to
    # now - which would have discarded the 3.0s (and whatever real
    # distance the blind travelled in that time) that passed under the
    # guess before this echo arrived.
    assert cover._move_start_position == 42
    assert cover._move_start_time == 1_000.0
    # Confirming an already-tracked guess is not a new move either - the
    # already-live task is left running, not redundantly restarted.
    cover._start_position_tracking.assert_called_once_with()


async def test_handle_secondary_activity_does_nothing_without_a_confirmed_direction(
    hass: HomeAssistant,
) -> None:
    """Right after a Home Assistant restart - or any run where nothing has
    really confirmed a direction yet, see _last_confirmed_direction's own
    comment in __init__ - there is nothing to toggle from. Guessing one
    from scratch is exactly what this feature must never do.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50
    assert cover._last_confirmed_direction is None

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    cover._start_position_tracking.assert_not_called()


async def test_handle_secondary_activity_does_nothing_without_a_known_position(
    hass: HomeAssistant,
) -> None:
    """No real position to anchor the live estimate to either - same
    "never invent a fact" reasoning as the confirmed-direction guard above.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "opening"
    cover._attr_current_cover_position = None

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_opening is False
    assert cover._attr_is_closing is False
    cover._start_position_tracking.assert_not_called()


async def test_handle_secondary_activity_does_nothing_while_a_real_move_is_live(
    hass: HomeAssistant,
) -> None:
    """A real move - already picked up via _handle_event(), or Home-
    Assistant-issued - already owns is_opening/is_closing and the tracking
    loop, and must never be guessed over. This same check also debounces a
    held remote button's own repeated frames: once a guess itself starts
    tracking, this is what blocks every later frame of that same burst.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "opening"
    cover._attr_current_cover_position = 50
    cover._attr_is_closing = True
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_closing is True
    assert cover._attr_is_opening is False
    cover._start_position_tracking.assert_not_called()


async def test_handle_secondary_activity_does_nothing_while_a_command_is_in_flight(
    hass: HomeAssistant,
) -> None:
    """Mirrors the live-tracking guard above for the window described by
    self._command_in_flight's own comment in __init__: a set_cover_position()
    leg's own tracking does not start synchronously, so is_opening/is_closing
    can already belong to a real, in-flight command before tracking itself
    is live.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "closing"
    cover._attr_current_cover_position = 50
    cover._attr_is_opening = True
    cover._command_in_flight = True

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    cover._start_position_tracking.assert_not_called()


async def test_handle_secondary_activity_toggles_from_opening_to_a_guessed_close(
    hass: HomeAssistant,
) -> None:
    """The whole point of this feature: the real last confirmed direction
    was "opening", so a secondary identity's own frame whose command byte
    still doesn't decode (an opaque "irrelevant" stands in here for a real
    one _resolve_status_command() couldn't resolve - see the method's own
    docstring) toggles the guess to "closing" and drives the same real
    elapsed-time tracking a primary-confirmed move uses, anchored to the
    blind's own actual current position. Marked unconfirmed/non-durable
    throughout - never this blind's own CONF_LAST_CONFIRMED_POSITION backup
    - until a real echo takes over.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "opening"
    cover._attr_current_cover_position = 42

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_closing is True
    assert cover._attr_is_opening is False
    assert cover._target_position is None
    assert cover._move_start_position == 42
    assert cover._position_tracking_is_guessed is True
    cover._start_position_tracking.assert_called_once_with()
    cover._persist_last_confirmed_position.assert_not_called()
    api.record_position_update.assert_called_once_with(
        cover._command_device_id,
        cover._command_enum,
        source=cover._position_update_source,
        direction="closing",
        previous_position=42,
        new_position=42,
        position_source=cover._position_source_kind,
        confirmed_since_restart=True,
        status="unconfirmed - direction toggled",
    )


async def test_handle_secondary_activity_toggles_from_closing_to_a_guessed_open(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_handle_secondary_activity_toggles_from_opening_to_a_
    guessed_close for the opposite direction - the same symmetry the real
    STARTED_MOVING_UP/DOWN handling above already has.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._persist_last_confirmed_position = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "closing"
    cover._attr_current_cover_position = 17

    cover._handle_secondary_activity("irrelevant")

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._target_position is None
    assert cover._move_start_position == 17
    assert cover._position_tracking_is_guessed is True
    cover._start_position_tracking.assert_called_once_with()
    cover._persist_last_confirmed_position.assert_not_called()


async def test_handle_event_started_moving_takes_over_an_unconfirmed_guess(
    hass: HomeAssistant,
) -> None:
    """The primary identity's own reliably-decoded echo of a move guessed
    in the *opposite* direction - expected whenever the toggle guess
    itself turns out to have been wrong, see _handle_secondary_activity()'s
    own docstring, "Issue #85" - must take over with zero special-casing
    of its own: overwrite the guessed direction with the real one, clear
    the guessed flag, and rebase the baseline fresh, exactly like a
    genuinely new move. Contrast
    test_handle_secondary_activity_confirms_same_direction_guess_unrebased
    just above, for the opposite sub-case - the guess turning out to have
    been right all along - where the baseline must now be kept, not
    rebased.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "opening"
    cover._attr_current_cover_position = 42

    cover._handle_secondary_activity("irrelevant")  # guesses "closing"
    assert cover._attr_is_closing is True
    assert cover._position_tracking_is_guessed is True

    cover._handle_event(EVENT_STARTED_MOVING_UP)  # the real echo: opening

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._position_tracking_is_guessed is False
    assert cover._last_confirmed_direction == "opening"


# ---------------------------------------------------------------------------
# _has_live_position_tracking(): the predicate _handle_event() and
# _start_position_tracking() both now rely on to tell a position-tracking
# task that is genuinely still running apart from one merely sitting in
# the slot unmanaged (done, or mid-cancellation).
# ---------------------------------------------------------------------------


async def test_has_live_position_tracking_false_when_idle(
    hass: HomeAssistant,
) -> None:
    """A fresh/idle cover has no live position tracking."""
    cover = _build_cover(hass, MagicMock())

    assert cover._has_live_position_tracking() is False


async def test_has_live_position_tracking_false_when_task_already_done(
    hass: HomeAssistant,
) -> None:
    """A finished tracking task - the move already ended - is not live."""
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = True
    cover._position_update_task = fake_task

    assert cover._has_live_position_tracking() is False


async def test_has_live_position_tracking_false_when_task_is_cancelling(
    hass: HomeAssistant,
) -> None:
    """A task mid-cancellation must not count as live either.

    Mirrors _start_position_tracking()'s own pre-existing guard, which this
    helper now backs - see its own docstring.
    """
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = True
    cover._position_update_task = fake_task

    assert cover._has_live_position_tracking() is False


async def test_has_live_position_tracking_true_when_task_is_running(
    hass: HomeAssistant,
) -> None:
    """A task that is neither done nor cancelling counts as live."""
    cover = _build_cover(hass, MagicMock())
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task

    assert cover._has_live_position_tracking() is True


# ---------------------------------------------------------------------------
# _handle_event() STARTED_MOVING vs. a stale _target_position: a remote
# control or wall switch (or an electric strap winder's own local buttons)
# drives a move this entity never initiated, so _handle_event() is the
# *only* signal it ever gets - unlike async_open_cover()/async_close_
# cover(), it never otherwise gets a chance to clear a target left over
# from an earlier, not-cleanly-finished set_cover_position() leg.
# ---------------------------------------------------------------------------


async def test_handle_event_started_moving_clears_stale_target_if_untracked(
    hass: HomeAssistant,
) -> None:
    """Regression guard: an independently-triggered move must not inherit a
    stale target.

    _target_position can be left behind by an earlier set_cover_position()
    leg that never cleanly finished (test_async_open_cover_clears_stale_
    target_when_a_preserved_leg_fails's own docstring documents one way
    that happens - a failed leg is only one of several; a STOPPED echo
    that never arrives at all, the exact reliability problem this project
    keeps running into, is another). With no position-tracking task yet
    live, a STARTED_MOVING echo can only be *reporting* a move driven
    independently - a paired remote control, a wall switch, or an electric
    strap winder's own local buttons - never one this entity itself started
    (see _has_live_position_tracking()'s own docstring for why). Any
    leftover target is therefore stale and must not cut that move short:
    before this fix, _handle_event() never touched _target_position at
    all, so _async_position_update_loop() would auto-stop - and report -
    the blind at the old, unrelated percentage forever, even though it
    physically kept going to its real 100/0 end stop.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._target_position = 55  # stale, left over from an earlier leg
    assert cover._position_update_task is None  # nothing tracking yet

    cover._handle_event(EVENT_STARTED_MOVING_UP)

    assert cover._target_position is None
    assert cover._attr_is_opening is True


async def test_handle_event_started_moving_preserves_a_live_targets_position(
    hass: HomeAssistant,
) -> None:
    """A STARTED_MOVING echo confirming our own command must keep its target.

    Mirrors the regression guard above for the opposite case: when a
    position-tracking task is already live - which happens once async_
    open_cover()/async_close_cover()'s own control_blind_with_retry() call
    has actually succeeded - this echo is only confirming a move this
    entity already knows about, so its _target_position (a set_cover_
    position() leg's own, genuinely current target) is not stale and must
    survive untouched. See test_handle_event_during_a_pending_command_
    does_not_clear_its_target below for the other half of this same
    guard: a command still in flight, before its own tracking task exists
    yet.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task
    cover._target_position = 55  # a genuinely in-progress set_cover_position()

    cover._handle_event(EVENT_STARTED_MOVING_UP)

    assert cover._target_position == 55


async def test_handle_event_during_a_pending_command_does_not_clear_its_target(
    hass: HomeAssistant,
) -> None:
    """A concurrent echo arriving mid-command must not clear its target either.

    The two tests above only cover the two states that existed before
    self._command_in_flight was introduced: nothing of ours in flight at
    all, or a command whose own tracking task is already live. Between
    those two moments sits a real, non-theoretical window: async_open_
    cover()/async_close_cover() only start their own tracking task *after*
    control_blind_with_retry() actually succeeds (see test_async_open_
    cover_does_not_start_tracking_before_retry_succeeds), and that call
    can itself stay suspended for a real stretch - hub-wide lock
    contention, the busy-retry ack-wait. self._target_position is already
    set for the whole of that stretch whenever this is a set_cover_
    position() leg (_preserve_target=True), but self._position_update_
    task is still None.

    An independent, concurrently-triggered echo (a different remote
    press, a wall switch, an electric strap winder's own local buttons) can land at
    exactly that moment. Checking only _has_live_position_tracking() - as
    the first version of this fix did - would misread that window as
    "nothing of ours is happening" and wrongly null out a target this
    same entity's own in-flight command still needs, capping the leg at
    whatever the live estimate happens to be once tracking finally starts
    instead of the position it was actually asked to reach.
    self._command_in_flight exists specifically to keep that window from
    being mistaken for idle.
    """

    async def fake_retry(*_args: object, **_kwargs: object) -> bool:
        # Simulates a concurrent, independently-triggered echo landing
        # while this call is still suspended here - exactly the moment a
        # real hub-wide lock wait or busy-retry ack-wait can occupy.
        cover._handle_event(EVENT_STARTED_MOVING_UP)
        return True

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(side_effect=fake_retry)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._target_position = 70  # a genuinely in-progress set_cover_position()
    assert cover._position_update_task is None  # tracking hasn't started yet

    await cover.async_open_cover(_preserve_target=True)

    assert cover._target_position == 70


async def test_handle_event_stopped_does_not_clear_a_concurrent_commands_target(
    hass: HomeAssistant,
) -> None:
    """A STOPPED echo for a just-superseded move must not clear a new leg's target.

    Same self._command_in_flight window as the two tests above, but for
    the STOPPED branch instead of STARTED_MOVING - nothing there ever
    checked it, even though the branch's own comment already acknowledges
    a target can still be set when STOPPED arrives (it reads that as
    proof of an *external* interruption and clears it unconditionally on
    that assumption).

    Concrete scenario this misses: a set_cover_position() leg reverses
    direction while an older, different move is still live - say that
    older move is closing, and _async_position_update_loop()'s own
    auto-stop-at-target branch has already sent it a real stop. The new
    leg sets self._target_position to its own, brand new target
    synchronously (see async_set_cover_position()), then its own async_
    open_cover()/async_close_cover() call awaits _async_cancel_position_
    tracking() to tear down the superseded move's tracking task - a real
    suspension point, during which self._position_update_task is already
    cleared (the real method clears it synchronously before its own
    await), so _has_live_position_tracking() alone cannot tell this
    window apart from genuine idle, exactly as test_handle_event_during_
    a_pending_command_does_not_clear_its_target already established for
    STARTED_MOVING. If the older move's own genuine STOPPED echo lands
    during exactly that window, it is not an external interruption of the
    new leg at all - it is just confirming the move the new leg itself is
    in the middle of superseding - so it must not null out a target that
    belongs to a different, still in-flight command.
    """

    async def fake_cancel_tracking(*_args: object, **_kwargs: object) -> None:
        # Mirrors _async_cancel_position_tracking()'s own real order: it
        # clears self._position_update_task synchronously, before its own
        # suspension point - so by the time a concurrent echo could land
        # here, nothing is "live" there any more, and self._command_in_
        # flight is the only thing left that can tell this apart from
        # genuine idle.
        cover._position_update_task = None
        cover._handle_event(EVENT_STOPPED)

    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._async_cancel_position_tracking = AsyncMock(  # type: ignore[method-assign]
        side_effect=fake_cancel_tracking
    )
    # The superseded move: closing, so this new open() is not itself
    # mistaken for a redundant resend of the same direction (which would
    # skip the cancel-tracking await entirely via a different path).
    cover._attr_is_closing = True
    cover._attr_is_opening = False
    fake_task = MagicMock()
    fake_task.done.return_value = False
    fake_task.cancelling.return_value = False
    cover._position_update_task = fake_task
    cover._target_position = 70  # the new leg's own, brand new target

    await cover.async_open_cover(_preserve_target=True)

    assert cover._target_position == 70


# ---------------------------------------------------------------------------
# async_set_cover_position(): the position slider in the UI. Chains into
# async_open_cover()/async_close_cover() with _preserve_target=True so the
# tracking loop's existing partial-target logic (already covered above)
# does the actual driving - this only covers the routing/no-op decision
# itself.
# ---------------------------------------------------------------------------


async def test_set_cover_position_above_current_opens_toward_the_target(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 30

    await cover.async_set_cover_position(**{ATTR_POSITION: 80})

    assert cover._target_position == 80
    assert cover._attr_is_opening is True
    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_UP,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_set_cover_position_below_current_closes_toward_the_target(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 80

    await cover.async_set_cover_position(**{ATTR_POSITION: 30})

    assert cover._target_position == 30
    assert cover._attr_is_closing is True
    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_DOWN,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


async def test_set_cover_position_equal_to_current_while_moving_stops_instead(
    hass: HomeAssistant,
) -> None:
    """Reaching exactly the already-in-flight target by a new command of the
    same value must stop, not let the loop drive past it."""
    api = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_cover(hass, api)
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 50

    await cover.async_set_cover_position(**{ATTR_POSITION: 50})

    api.control_blind_stop.assert_awaited_once_with(
        cover._command_enum,
        device_id=cover._command_device_id,
        acked_at_out=ANY,
        stop_resends=cover._stop_resends,
        stop_resend_delay=cover._stop_resend_delay,
    )


async def test_set_cover_position_equal_to_current_while_idle_is_a_noop(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    api.control_blind = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 50

    await cover.async_set_cover_position(**{ATTR_POSITION: 50})

    api.control_blind.assert_not_awaited()


async def test_set_cover_position_zero_with_unknown_position_still_closes(
    hass: HomeAssistant,
) -> None:
    """set_cover_position(0) on a cover whose position has never been
    confirmed (None) must still send a close command.

    Found in review: the None->0 default this method applies to
    current_position, purely so the comparisons/logging below have a
    number to work with, was also being read as "already at 0" once
    compared against a requested target of 0 - the one target value that
    coincides with that default - so this used to return as a silent
    no-op without ever sending anything, unlike every other target value,
    which was never affected since it could never equal the defaulted 0.
    """
    api = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_cover(hass, api)
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    assert cover._attr_current_cover_position is None

    await cover.async_set_cover_position(**{ATTR_POSITION: 0})

    assert cover._target_position == 0
    assert cover._attr_is_closing is True
    api.control_blind_with_retry.assert_awaited_once_with(
        cover._command_enum,
        CMD_DOWN,
        device_id=cover._command_device_id,
        move_resends=cover._move_resends,
        move_resend_delay=cover._move_resend_delay,
    )


# ---------------------------------------------------------------------------
# _handle_manual_position_sync() / _handle_calibration_completed(): the two
# other ways a position becomes authoritative without a live command -
# confirmed by a person via Developer Tools, or by finishing a calibration
# run.
# ---------------------------------------------------------------------------


async def test_handle_manual_position_sync_applies_the_confirmed_position(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_is_opening = True
    cover._attr_current_cover_position = 61
    cover._target_position = 90

    cover._handle_manual_position_sync(73)

    assert cover._attr_current_cover_position == 73
    assert cover._attr_is_closed is False
    assert cover._attr_is_opening is False
    assert cover._target_position is None
    assert cover._position_confirmed_since_restart is True
    cover._stop_position_tracking.assert_called_once_with()


# ---------------------------------------------------------------------------
# _handle_motor_position(): applies a position a motor reports on its own, via
# the separate "sl" frame some hardware sends while standing still (see
# docs/motor-position.md and api.py's parse_motor_position_frame()). The
# motor's own 0=open/100=closed scale is the opposite of Home Assistant's, so
# every expected position below is 100 minus the raw value the motor itself
# reported, matching _handle_motor_position()'s own conversion.
# ---------------------------------------------------------------------------


async def test_handle_motor_position_applies_a_new_confirmed_position(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 61
    cover._position_source_kind = "estimated"

    cover._handle_motor_position(20, "00")  # motor scale: 20 -> HA scale: 80

    assert cover._attr_current_cover_position == 80
    assert cover._attr_is_closed is False
    assert cover._position_source_kind == "motor report"
    assert cover._position_confirmed_since_restart is True
    cover._stop_position_tracking.assert_called_once_with()
    api.record_position_update.assert_called_once()
    # The diagnostics/Developer Tools view (api.get_last_position_update(),
    # read by diagnostics.py and config_flow.py) must be able to tell a
    # motor-confirmed position apart from a plain elapsed-time estimate -
    # both the "status" label and the "position_source" kind need to be
    # distinct from the "estimated"/"estimated/unconfirmed" values used
    # elsewhere, not merely collapse into one of those.
    _, update_kwargs = api.record_position_update.call_args
    assert update_kwargs["status"] == "confirmed via sl frame"
    assert update_kwargs["position_source"] == "motor report"


async def test_handle_motor_position_reports_the_move_start_as_previous(
    hass: HomeAssistant,
) -> None:
    """Regression: a motor's own "sl" report, arriving as the FIRST real
    confirmation of a move's conclusion. self._move_start_time is
    already None (and self._move_start_position already cleared) by the
    time this runs, e.g. because async_stop_cover() or the intermediate-
    target branch already sent its own optimistic report for the same
    stop and deliberately left self._move_start_report_pending True for
    this very confirmation (see each one's own docstring, K1) - a
    legitimate, expected ordering for an echo-capable motor, not just a
    synthetic precondition. self._last_known_move_start_position - never
    cleared at move conclusion, unlike self._move_start_position itself
    - survives this and is read instead.

    Contrast test_handle_motor_position_falls_back_to_live_when_already_
    reported below: once something else has already reported this same
    move's conclusion, a further report - this delayed "sl" confirming
    the same move a second time, or a genuinely stray later one - no
    longer gets the stale field; see self._move_start_report_pending's
    own comment in __init__ for why.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    # Mimics the state right after a plain full-travel-to-endstop branch
    # already concluded this same move: _move_start_time/_move_start_
    # position are already cleared, but _last_known_move_start_position -
    # set when the move actually began, at 100% - is not, and nothing has
    # reported this move's conclusion to diagnostics yet.
    cover._attr_current_cover_position = 0
    cover._move_start_time = None
    cover._move_start_position = None
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = True
    cover._position_source_kind = "estimated from full travel"

    cover._handle_motor_position(100, "00")  # motor scale: 100 -> HA scale: 0

    api.record_position_update.assert_called_once()
    _, update_kwargs = api.record_position_update.call_args
    assert update_kwargs["previous_position"] == 100
    assert update_kwargs["new_position"] == 0
    assert cover._move_start_report_pending is False


async def test_handle_motor_position_falls_back_to_live_when_already_reported(
    hass: HomeAssistant,
) -> None:
    """Regression, found in a second round of review: without
    self._move_start_report_pending, a motor's own "sl" report arriving
    once some OTHER path (a plain full-travel branch, a STOPPED echo, a
    manual stop) has already reported this same move's conclusion - or a
    motor resending its own "sl" frame long afterward, with no new move
    behind it at all - kept re-showing that move's own, now-stale start
    as "previous" instead of the stationary cover's own position for
    both previous and new. self._last_known_move_start_position is
    itself never cleared, so only self._move_start_report_pending (see
    its own comment in __init__) tells this method whether it is really
    the first to report this move's conclusion.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 0
    cover._move_start_time = None
    cover._move_start_position = None
    # Set when the move began, at 100% - but already reported by some
    # other path (_move_start_report_pending already False), exactly as
    # every real conclusion site leaves it once it has run.
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = False
    cover._position_source_kind = "estimated from full travel"

    cover._handle_motor_position(100, "00")  # motor scale: 100 -> HA scale: 0

    api.record_position_update.assert_called_once()
    _, update_kwargs = api.record_position_update.call_args
    assert update_kwargs["previous_position"] == 0
    assert update_kwargs["new_position"] == 0


async def test_handle_motor_position_skips_redundant_confirmation_after_stopped(
    hass: HomeAssistant,
) -> None:
    """The other half of the real-log gap test_handle_event_stopped_
    skips_a_redundant_repeat_confirmation fixes for STOPPED's own
    repeats: a delayed "sl" motor-position report arriving after a
    primary/secondary identity's STOPPED already confirmed this exact
    move's conclusion must not clobber that still-accurate diagnostics
    record with a content-free "previous == new" copy of itself either -
    found by a review agent auditing that fix, which only covered
    _apply_decoded_event()'s own STOPPED branch, not this entirely
    separate method.

    Unlike test_handle_motor_position_falls_back_to_live_when_already_
    reported above (self._position_source_kind == "estimated from full
    travel", a position-tracking-loop conclusion with no device
    confirmation yet - still recorded so the switch to a confirmed
    source stays visible), self._position_source_kind here is
    "primary status"/"secondary identity activity" - a genuine device
    STOP confirmation _handle_event()/_handle_secondary_activity() just
    set - so this report adds no new information and must be skipped.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 84
    cover._move_start_time = None
    cover._move_start_position = None
    cover._last_known_move_start_position = 100
    cover._move_start_report_pending = False
    cover._position_source_kind = "primary status"

    # A resend of the same already-confirmed stop: skipped entirely.
    cover._handle_motor_position(16, "00")  # motor scale: 16 -> HA scale: 84

    assert cover._attr_current_cover_position == 84
    api.record_position_update.assert_not_called()

    # A motor report for a genuinely different position must still
    # record normally - this guard only ever suppresses a no-op repeat.
    cover._position_source_kind = "secondary identity activity"
    cover._handle_motor_position(20, "00")  # motor scale: 20 -> HA scale: 80

    assert cover._attr_current_cover_position == 80
    api.record_position_update.assert_called_once()


async def test_handle_motor_position_ignores_reports_while_the_motor_is_moving(
    hass: HomeAssistant,
) -> None:
    """direction "01"/"02" means the motor is still moving - the
    time-based estimate stays in charge until it reports "00" (stopped).
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 61

    cover._handle_motor_position(20, "01")
    cover._handle_motor_position(20, "02")

    assert cover._attr_current_cover_position == 61
    api.record_position_update.assert_not_called()


@pytest.mark.parametrize(
    ("is_opening", "is_closing", "move_start_time"),
    [
        (True, False, None),
        (False, True, None),
        # The new guard this feature adds: _move_start_time can still be
        # set even in a moment where is_opening/is_closing briefly are
        # not (an internal phase change mid-move) - a stray report must
        # not be mistaken for that move's own end in that gap either, see
        # _handle_motor_position()'s own docstring for why a wrongly
        # applied one was observed to make some covers' auto-stop-at-
        # target logic stop early.
        (False, False, 123.0),
    ],
)
async def test_handle_motor_position_ignores_reports_during_any_part_of_a_move(
    hass: HomeAssistant,
    is_opening: bool,
    is_closing: bool,
    move_start_time: float | None,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 61
    cover._attr_is_opening = is_opening
    cover._attr_is_closing = is_closing
    cover._move_start_time = move_start_time

    cover._handle_motor_position(20, "00")

    assert cover._attr_current_cover_position == 61
    api.record_position_update.assert_not_called()


async def test_handle_motor_position_skips_a_redundant_identical_confirmation(
    hass: HomeAssistant,
) -> None:
    """A second "sl" report confirming the exact same resting position
    already applied by an earlier motor report must not trigger a second
    async_write_ha_state()/history entry for what is really one physical
    event - the duplicate-dashboard-timestamp symptom this feature's own
    CHANGELOG entry describes. Only the first confirmation after a move
    (position_source_kind not yet "motor report") is ever recorded this
    way; a second, identical one is a no-op.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 80
    cover._position_source_kind = "motor report"  # already confirmed once

    cover._handle_motor_position(20, "00")  # same position again (100-20=80)

    assert cover._attr_current_cover_position == 80
    api.record_position_update.assert_not_called()


async def test_handle_motor_position_does_not_bump_motor_report_time_on_a_duplicate(
    hass: HomeAssistant,
) -> None:
    """self._motor_report_time (exposed via extra_state_attributes) must
    stay exactly as untouched by a skipped, redundant confirmation as
    self._attr_current_cover_position itself is - see
    test_handle_motor_position_skips_a_redundant_identical_confirmation
    above for the position/async_write_ha_state() side of this same
    guard. Bumping the timestamp here even though nothing else changed
    would reintroduce the "duplicate dashboard timestamp" regression this
    feature's own guards exist to avoid, just one attribute over.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._attr_current_cover_position = 80
    cover._position_source_kind = "motor report"  # already confirmed once
    cover._motor_report_time = "2026-01-01T00:00:00"

    cover._handle_motor_position(20, "00")  # same position again (100-20=80)

    assert cover._motor_report_time == "2026-01-01T00:00:00"


async def test_extra_state_attributes_reflects_the_latest_motor_report(
    hass: HomeAssistant,
) -> None:
    """extra_state_attributes must surface the same position_source/
    motor_report_time a motor-confirmed update just set, so the
    distinction is visible on the entity itself (Developer Tools ->
    States, dashboards, automations) and not only through diagnostics.py
    or the Developer Tools test-motor page.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 61
    # "startup default" is _position_source_kind's own real initial value
    # (set in __init__) - unlike the "status" field recorded alongside it
    # (api.py's record_position_update()), _position_source_kind itself
    # never actually takes the value "estimated" in production.
    cover._position_source_kind = "startup default"
    assert cover.extra_state_attributes == {
        "position_source": "startup default",
        "motor_report_time": None,
    }

    cover._handle_motor_position(20, "00")  # motor scale: 20 -> HA scale: 80

    attributes = cover.extra_state_attributes
    assert attributes["position_source"] == "motor report"
    assert attributes["motor_report_time"] is not None


async def test_extra_state_attributes_translates_position_source(
    hass: HomeAssistant,
) -> None:
    """position_source must go through the same translate_phrase() lookup
    the Developer Tools page already applies to this identical
    self._position_source_kind value (config_flow.py's own
    "position_source" placeholder) - otherwise a non-English installation
    would see raw English literals like "secondary identity activity"
    newly appear directly on the entity/dashboard, inconsistent with how
    the very same value already reads on that page.
    """
    hass.config.language = "de"
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._position_source_kind = "secondary identity activity"

    assert cover.extra_state_attributes["position_source"] == (
        "Aktivität der sekundären Identität"
    )


async def test_handle_motor_position_records_the_first_confirmation_even_if_unchanged(
    hass: HomeAssistant,
) -> None:
    """The time-based estimate can coincidentally already land on the
    exact position the motor later confirms (a full-range move, say) -
    that first confirmation is still worth recording, since the position
    *source* visibly changes from estimated to confirmed even though the
    number does not; see test_handle_motor_position_skips_a_redundant_
    identical_confirmation above for the different, second-time case
    this does not cover.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._stop_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 80
    cover._position_source_kind = "estimated"

    cover._handle_motor_position(20, "00")

    assert cover._position_source_kind == "motor report"
    api.record_position_update.assert_called_once()


async def test_handle_calibration_completed_ignores_a_different_device(
    hass: HomeAssistant,
) -> None:
    """Every SchellenbergCover instance listens on the shared
    SIGNAL_CALIBRATION_COMPLETED signal (see async_added_to_hass), so this
    guard is what keeps one blind's calibration from resetting every other
    configured blind to 0% as well.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_id="ABCDEF", device_enum="10")
    cover._attr_current_cover_position = 55

    cover._handle_calibration_completed("A_DIFFERENT_DEVICE", "10", 12.0, 9.0, 0)

    assert cover._attr_current_cover_position == 55


async def test_handle_calibration_completed_ignores_a_sibling_sharing_device_id(
    hass: HomeAssistant,
) -> None:
    """Same device_id, different enum - a genuine multi-channel-remote
    sibling, not a different device - must be ignored too.

    Regression test: self._device_id (unique only for a subentry paired
    after the composite unique_id fix - see that fix's own comment in
    config_flow.py) used to be this guard's whole comparison, so two
    channels of the same remote were indistinguishable here and one's
    recalibration could silently overwrite the other's travel times and
    position. Found in review.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_id="ABCDEF", device_enum="10")
    cover._attr_current_cover_position = 55

    cover._handle_calibration_completed("ABCDEF", "11", 12.0, 9.0, 0)

    assert cover._attr_current_cover_position == 55


async def test_handle_calibration_completed_updates_travel_times_and_closes(
    hass: HomeAssistant,
) -> None:
    """ending_position=0: the close leg ran last, see
    options_flow_calibration.py's calibration_initial_state step.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_id="ABCDEF", device_enum="10")
    cover._attr_current_cover_position = 55

    cover._handle_calibration_completed("ABCDEF", "10", 18.5, 16.5, 0)

    assert cover._travel_time_open == 18.5
    assert cover._travel_time_close == 16.5
    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True
    assert cover._position_confirmed_since_restart is True


async def test_handle_calibration_completed_can_end_open_instead_of_closed(
    hass: HomeAssistant,
) -> None:
    """Mirror of the test above with ending_position=100: when the person
    chose to measure the close leg first, the open leg runs last and the
    blind ends up fully open, not closed - calibration's result is no
    longer hardcoded to 0.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_id="ABCDEF", device_enum="10")
    cover._attr_current_cover_position = 55

    cover._handle_calibration_completed("ABCDEF", "10", 18.5, 16.5, 100)

    assert cover._travel_time_open == 18.5
    assert cover._travel_time_close == 16.5
    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False
    assert cover._position_confirmed_since_restart is True


# ---------------------------------------------------------------------------
# async_added_to_hass(): restoring the last known position after a restart
# (there is no hardware to ask), and wiring up the signal that lets
# _handle_event() react to activity overheard on this blind's status
# identity.
# ---------------------------------------------------------------------------


async def test_added_to_hass_restores_position_from_the_current_position_attribute(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(
            "cover.living_room_blind", "open", {ATTR_CURRENT_POSITION: 73}
        )
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 73
    assert cover._attr_is_closed is False


async def test_added_to_hass_restores_position_from_a_plain_closed_state(
    hass: HomeAssistant,
) -> None:
    """A restored state with no current_position attribute (e.g. from an
    older version that never recorded one) falls back to the plain
    open/closed state string.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(cover.entity_id, "closed")
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_added_to_hass_leaves_position_unknown_when_nothing_was_restored(
    hass: HomeAssistant,
) -> None:
    """A brand-new entity with no prior Home Assistant state at all, and no
    CONF_INITIAL_POSITION in its device_data either (e.g. a blind paired
    before that key existed, or via a manual-entry path that never
    calibrated) - see the sibling test right below for the case where
    that key *is* present.

    Defaulting to 0%/closed here would make every such blind on a hub
    show closed right after a Home Assistant restart, even ones that
    were not actually closed - see this branch's own comment in
    cover.py. Position/is_closed are both already None from __init__,
    so leaving them untouched is what actually reports "unknown"
    rather than a specific, wrong answer.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position is None
    assert cover._attr_is_closed is None


async def test_added_to_hass_uses_calibration_ending_position_when_nothing_was_restored(
    hass: HomeAssistant,
) -> None:
    """No restored HA state, but the subentry carries the position
    calibration actually ended at (see options_flow_calibration.py's
    calibration_initial_state step and cover.py's own
    _initial_position_from_calibration) - that real measured value should
    be used instead of unconditionally defaulting to closed.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_INITIAL_POSITION: 100})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False


async def test_added_to_hass_prefers_restored_state_over_calibration_ending_position(
    hass: HomeAssistant,
) -> None:
    """Restored Home Assistant state - the blind's actual last known
    position - outranks CONF_INITIAL_POSITION, which only ever reflects
    where calibration itself ended, possibly a while ago: the fallback
    above must stay a fallback, used only when nothing was restored.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_INITIAL_POSITION: 100})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(
            "cover.living_room_blind", "closed", {ATTR_CURRENT_POSITION: 0}
        )
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_added_to_hass_prefers_initial_position_for_newly_registered_entity(
    hass: HomeAssistant,
) -> None:
    """A newly registered blind (is_newly_registered_entity=True - set by
    async_setup_entry only the first time a blind_id's stable unique ID is
    set up, see the test_async_setup_entry_marks_*_as_newly_registered*
    tests below) trusts CONF_INITIAL_POSITION over a restored HA state,
    the same way a live fresh-calibration cache hit would.

    This reproduces the reported bug directly: pairing/calibrating a
    blind that ends up fully closed, where the legacy-unique_id migration
    in async_setup_entry hands the new entity a stale restored state of
    "open" left over from an earlier pairing of the same remote. Without
    this override, the cover would incorrectly show open/100% -
    disabling the "open" button until the person manually closes it once
    - even though calibration just confirmed it is physically closed.

    Contrast with
    test_added_to_hass_prefers_restored_state_over_calibration_ending_position
    above, which covers the *default* (is_newly_registered_entity=False)
    case: an already-established blind reloading for some unrelated
    reason (e.g. a different blind being paired), where the restored
    state is the trustworthy, current one and must NOT be overridden by
    that blind's own, possibly years-old CONF_INITIAL_POSITION.
    """
    api = MagicMock()
    cover = _build_cover(
        hass,
        api,
        device_data={CONF_INITIAL_POSITION: 0},
        is_newly_registered_entity=True,
    )
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(
            "cover.living_room_blind", "open", {ATTR_CURRENT_POSITION: 100}
        )
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 0
    assert cover._attr_is_closed is True


async def test_added_to_hass_prefers_fresh_calibration_over_restored_state(
    hass: HomeAssistant,
) -> None:
    """A calibration that just finished, in the same "Pair and calibrate"
    run that is creating this entity for the first time, outranks even a
    restored Home Assistant state - unlike CONF_INITIAL_POSITION above,
    which a restored state always beats. A reused blind_id (the same
    remote paired, removed, and paired again) can restore a leftover
    position from that earlier, unrelated device; what calibration just
    measured, seconds ago, is the one value guaranteed to be current.
    """
    api = MagicMock()
    api.pop_fresh_calibration_position.return_value = 100
    cover = _build_cover(hass, api, device_data={CONF_INITIAL_POSITION: 0})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(
            "cover.living_room_blind", "closed", {ATTR_CURRENT_POSITION: 0}
        )
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False
    api.pop_fresh_calibration_position.assert_called_once_with(cover._blind_id)


async def test_added_to_hass_uses_own_backup_when_nothing_was_restored_from_ha(
    hass: HomeAssistant,
) -> None:
    """No restored Home Assistant state, but this blind's own
    CONF_LAST_CONFIRMED_POSITION backup is set (see that constant's own
    comment in const.py) - used instead of falling all the way back to
    CONF_INITIAL_POSITION, which only ever reflects where calibration
    itself ended, possibly a while ago.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_LAST_CONFIRMED_POSITION: 42})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 42
    assert cover._attr_is_closed is False
    assert cover._position_source_kind == "restored own backup"


async def test_added_to_hass_prefers_restored_ha_state_over_own_backup(
    hass: HomeAssistant,
) -> None:
    """Restored Home Assistant state outranks this blind's own
    CONF_LAST_CONFIRMED_POSITION backup - the backup is a fallback for
    when restore_state has nothing at all, not a second opinion to weigh
    against a real restored state.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, device_data={CONF_LAST_CONFIRMED_POSITION: 42})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=State(
            "cover.living_room_blind", "open", {ATTR_CURRENT_POSITION: 73}
        )
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 73
    assert cover._position_source_kind == "restored HA state"


async def test_added_to_hass_prefers_own_backup_over_calibration_ending_position(
    hass: HomeAssistant,
) -> None:
    """This blind's own CONF_LAST_CONFIRMED_POSITION backup outranks
    CONF_INITIAL_POSITION when both are present and nothing was restored
    from Home Assistant - the backup is kept current by every genuinely
    confirmed position since, while CONF_INITIAL_POSITION only ever
    reflects where calibration itself ended, possibly much earlier.
    """
    api = MagicMock()
    cover = _build_cover(
        hass,
        api,
        device_data={CONF_INITIAL_POSITION: 0, CONF_LAST_CONFIRMED_POSITION: 42},
    )
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 42
    assert cover._attr_is_closed is False


async def test_added_to_hass_prefers_fresh_calibration_over_own_backup(
    hass: HomeAssistant,
) -> None:
    """A calibration that just finished, in the same "Pair and calibrate"
    run, outranks this blind's own CONF_LAST_CONFIRMED_POSITION backup too
    - not just a restored Home Assistant state - for the same reason
    test_added_to_hass_prefers_fresh_calibration_over_restored_state above
    gives: what calibration just measured, seconds ago, is the one value
    guaranteed to be current.
    """
    api = MagicMock()
    api.pop_fresh_calibration_position.return_value = 100
    cover = _build_cover(hass, api, device_data={CONF_LAST_CONFIRMED_POSITION: 0})
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )

    await cover.async_added_to_hass()

    assert cover._attr_current_cover_position == 100
    assert cover._attr_is_closed is False
    api.pop_fresh_calibration_position.assert_called_once_with(cover._blind_id)


async def test_added_to_hass_wires_up_the_status_identity_signal(
    hass: HomeAssistant,
) -> None:
    """The dispatcher signal subscribed to must exactly match the one
    _handle_event's own status identity would be broadcast on - this is an
    end-to-end check of that string assembly, not just that *some* callback
    got registered.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, status_device_id="FEDCBA", status_enum="05")
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]

    await cover.async_added_to_hass()
    async_dispatcher_send(
        hass, f"{SIGNAL_DEVICE_EVENT}_FEDCBA_05", EVENT_STARTED_MOVING_UP
    )
    await hass.async_block_till_done()

    assert cover._attr_is_opening is True


async def test_added_to_hass_wires_up_the_motor_position_signal(
    hass: HomeAssistant,
) -> None:
    """Keyed by status device_id alone (no enum), matching how api.py's
    _handle_message() dispatches a validated "sl" position report - see
    that call site's own comment in cover.py's async_added_to_hass() for
    why no enum is part of this signal, unlike SIGNAL_DEVICE_EVENT above.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, status_device_id="FEDCBA", status_enum="05")
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 61

    await cover.async_added_to_hass()
    async_dispatcher_send(hass, f"{SIGNAL_MOTOR_POSITION}_FEDCBA", 20, "00")
    await hass.async_block_till_done()

    assert cover._attr_current_cover_position == 80  # motor scale: 20 -> HA scale: 80


async def test_added_to_hass_wires_up_each_secondary_status_identity_signal(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_added_to_hass_wires_up_the_status_identity_signal for a
    secondary identity: its own dispatcher signal must reach
    _handle_secondary_activity(), not directly _handle_event() - so an
    identity whose command byte still doesn't decode (like "whatever"
    here) keeps its own fallback toggle-guess behavior.
    """
    api = MagicMock()
    cover = _build_cover(hass, api, secondary_status_identities=(("112233", "07"),))
    cover.async_get_last_state = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._last_confirmed_direction = "closing"
    cover._attr_current_cover_position = 50

    await cover.async_added_to_hass()
    async_dispatcher_send(hass, f"{SIGNAL_DEVICE_EVENT}_112233_07", "whatever")
    await hass.async_block_till_done()

    assert cover._attr_is_opening is True  # toggled from "closing"


async def test_real_incoming_frame_reaches_a_real_cover_through_the_dispatcher(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> None:
    """The one real send-to-receive dispatcher contract test in this
    project - see this file's own module docstring for why the two tests
    right above this one do not already cover it.

    "ss238FC96F01260400ED" is copied verbatim from
    test_handle_message_ss_frame_command_byte_matches_issue_85_capture in
    test_api.py (a real SmartFriends-box capture): enum=23, device=8FC96F,
    command byte 01 (CMD_UP/EVENT_STARTED_MOVING_UP). Registering that same
    device/enum as this cover's primary status identity is what makes
    connected_api._handle_message() - the exact method
    SchellenbergProtocol.data_received() calls for every line read off the
    real serial port - actually send the suffixed SIGNAL_DEVICE_EVENT
    cover.py's _handle_event() is subscribed to, instead of silently
    dropping an unregistered frame.
    """
    connected_api.register_entity(
        "8FC96F",
        "23",
        "Wohnzimmer Rolladen",
        command_device_id="8FC96F",
        command_enum="23",
    )
    cover = _build_cover(
        hass,
        connected_api,
        device_id="8FC96F",
        device_enum="23",
        device_name="Wohnzimmer Rolladen",
    )
    cover.async_get_last_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    await cover.async_added_to_hass()

    connected_api._handle_message("ss238FC96F01260400ED")
    await hass.async_block_till_done()

    assert cover._attr_is_opening is True
    assert cover._attr_is_closing is False
    assert cover._position_tracking_is_guessed is False
    assert cover._position_source_kind == "primary status"
    assert cover._position_update_source == (
        f"primary status 8FC96F/23 command {EVENT_STARTED_MOVING_UP}"
    )
    cover._start_position_tracking.assert_called_once_with()


async def test_real_group_key_frame_colliding_primary_secondary_labels_as_primary(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
) -> None:
    """A single cover whose own primary AND secondary identity both reduce
    to the same group enum must still be labeled as a primary match
    (found in review, GimpArm/schellenberg_usb#117 follow-up): "Küchenrolladen
    2" is paired with primary identity 7953A7/33 and secondary identity
    7953A7/53 - both of which reduce to group enum 03 (0x33 & 0x0F ==
    0x53 & 0x0F == 0x03). A single incoming group-key frame for enum 03
    therefore matches this one cover's identity twice over
    (_find_group_registrations() correctly returns both), which would
    previously fire *both* of cover.py's dispatcher subscriptions on the
    very same cover instance for the very same frame - _handle_event()
    (primary) and _handle_secondary_activity() (secondary) - with the
    second call's diagnostics labeling silently overwriting the first's,
    even though the actual tracked move (deduplicated by
    _has_live_tracking_in_direction()) was correctly driven by the
    primary match throughout.

    api.py's dispatch loop now skips the secondary identity's own group
    signal for any entity whose primary identity is also a group match on
    the same frame, so only _handle_event() ever fires here -
    _position_source_kind/_position_update_source below must show the
    primary labeling, never "secondary identity activity".
    """
    connected_api.register_entity(
        "7953A7",
        "33",
        "Küchenrolladen 2",
        command_device_id="7953A7",
        command_enum="33",
        secondary_status_identities=[("7953A7", "53")],
    )
    cover = _build_cover(
        hass,
        connected_api,
        device_id="7953A7",
        device_enum="33",
        device_name="Küchenrolladen 2",
        secondary_status_identities=[("7953A7", "53")],
    )
    cover.async_get_last_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50
    await cover.async_added_to_hass()

    connected_api._handle_message("ss" + "03" + "7953A7" + CMD_DOWN + "C80100A5")
    await hass.async_block_till_done()

    assert cover._attr_is_closing is True
    assert cover._position_source_kind == "primary status"
    assert cover._position_update_source == (
        f"primary status 7953A7/33 command {CMD_DOWN}"
    )
    cover._start_position_tracking.assert_called_once_with()


async def test_real_group_key_frame_exact_primary_match_with_reducing_secondary(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
) -> None:
    """A narrower variant of the collision above (found in a further
    review round): here the incoming frame's own enum is an *exact*
    match for the cover's primary identity itself, while that same
    cover's secondary identity separately reduces to that same enum -
    "Küchenrolladen 2" is paired with primary identity 7953A7/03
    (matched exactly, so `registration` is this entry and it is excluded
    from `group_registrations` via `exclude_identity`) and secondary
    identity 7953A7/53 (53 & 0x0F == 03, so it still lands inside
    `group_registrations`, unlike the primary entry).

    `primary_matched_commands` used to be built only from
    `group_registrations`, which here holds only the secondary entry -
    the primary entry is invisible to it, having been excluded as the
    exact match - so the secondary entry's own dedup check would always
    miss, firing `_handle_secondary_activity()` right after
    `_handle_event()` already ran for the exact primary match and
    silently relabeling the diagnostics fields back to "secondary
    identity activity", exactly the clobber this dedup exists to
    prevent. `registration`'s own identity must be folded into
    `primary_matched_commands` too whenever it is itself primary, so
    this case is caught the same way the fully-reduced collision above
    already is.
    """
    connected_api.register_entity(
        "7953A7",
        "03",
        "Küchenrolladen 2",
        command_device_id="7953A7",
        command_enum="03",
        secondary_status_identities=[("7953A7", "53")],
    )
    cover = _build_cover(
        hass,
        connected_api,
        device_id="7953A7",
        device_enum="03",
        device_name="Küchenrolladen 2",
        secondary_status_identities=[("7953A7", "53")],
    )
    cover.async_get_last_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
    cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
    cover._attr_current_cover_position = 50
    await cover.async_added_to_hass()

    connected_api._handle_message("ss" + "03" + "7953A7" + CMD_DOWN + "C80100A5")
    await hass.async_block_till_done()

    assert cover._attr_is_closing is True
    assert cover._position_source_kind == "primary status"
    assert cover._position_update_source == (
        f"primary status 7953A7/03 command {CMD_DOWN}"
    )
    cover._start_position_tracking.assert_called_once_with()


async def test_real_group_key_frame_two_covers_sharing_a_title_both_update(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
) -> None:
    """The primary/secondary collision dedup above (found in review,
    GimpArm/schellenberg_usb#117 follow-up) used to key its "already
    handled as a primary match" check by each registration's own
    entity_name (a cover's display title) - free text a person can set to
    anything, including the same title on two entirely unrelated covers
    (most plausibly right after a rename, which no longer reloads the hub
    and so can leave an in-memory registration's own cached entity_name
    stale and coincidentally matching another cover's current title until
    a restart). Two genuinely different covers sharing a title must both
    still receive their own group match; api.py's dedup is keyed by
    (command_device_id, command_enum) instead precisely so this can't
    happen.

    Two covers both titled "Küchenrolladen 2": the first's own primary
    identity is 7953A7/33 (reduces to group enum 03), the second is an
    unrelated device (command identity AAAAAA/11, which does not reduce
    to 03) that separately has 7953A7/53 registered as a *secondary*
    status identity (53 & 0x0F == 03 too). A single group-key frame for
    enum 03 must reach both: the first via _handle_event() (primary), the
    second via _handle_secondary_activity() (secondary) - not have the
    second silently dropped merely for sharing the first's title.
    """
    connected_api.register_entity(
        "7953A7",
        "33",
        "Küchenrolladen 2",
        command_device_id="7953A7",
        command_enum="33",
    )
    connected_api.register_entity(
        "AAAAAA",
        "11",
        "Küchenrolladen 2",
        command_device_id="AAAAAA",
        command_enum="11",
        secondary_status_identities=[("7953A7", "53")],
    )
    primary_cover = _build_cover(
        hass,
        connected_api,
        device_id="7953A7",
        device_enum="33",
        device_name="Küchenrolladen 2",
    )
    primary_cover.entity_id = "cover.kuechenrolladen_2_a"
    secondary_cover = _build_cover(
        hass,
        connected_api,
        device_id="AAAAAA",
        device_enum="11",
        device_name="Küchenrolladen 2",
        secondary_status_identities=[("7953A7", "53")],
    )
    secondary_cover.entity_id = "cover.kuechenrolladen_2_b"
    for cover in (primary_cover, secondary_cover):
        cover.async_get_last_state = AsyncMock(return_value=None)  # type: ignore[method-assign]
        cover._start_position_tracking = MagicMock()  # type: ignore[method-assign]
        cover._attr_current_cover_position = 50
        await cover.async_added_to_hass()

    connected_api._handle_message("ss" + "03" + "7953A7" + CMD_DOWN + "C80100A5")
    await hass.async_block_till_done()

    assert primary_cover._attr_is_closing is True
    assert primary_cover._position_source_kind == "primary status"
    assert secondary_cover._attr_is_closing is True
    assert secondary_cover._position_source_kind == "secondary identity activity"


# ---------------------------------------------------------------------------
# async_setup_entry(): turns each saved blind subentry into a device-registry
# device plus one SchellenbergCover, keyed on the subentry's own unique_id -
# a stable per-blind ID that survives a re-pair onto a different RF channel
# - rather than the raw RF command identity that is only ever used to
# transmit. It also migrates a pre-stable-ID entity's unique_id onto the
# current format when it finds one. See the module docstring for why this
# is the one place here that drives the real function instead of building
# the entity by hand.
# ---------------------------------------------------------------------------


def _build_hub_entry(hass: HomeAssistant, api: Any) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SERIAL_PORT: "/dev/fake"})
    entry.add_to_hass(hass)
    entry.runtime_data = api
    return entry


def _add_blind_subentry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    unique_id: str | None = "ABCDEF",
    title: str = "Living Room Blind",
    data: dict[str, Any] | None = None,
) -> ConfigSubentry:
    if data is None:
        data = {
            CONF_DEVICE_ID: "ABCDEF",
            CONF_DEVICE_ENUM: "10",
            CONF_STATUS_DEVICE_ID: "ABCDEF",
            CONF_STATUS_ENUM: "10",
            CONF_OPEN_TIME: 20.0,
            CONF_CLOSE_TIME: 18.0,
        }
    subentry = ConfigSubentry(
        data=MappingProxyType(data),
        subentry_type=SUBENTRY_TYPE_BLIND,
        title=title,
        unique_id=unique_id,
    )
    hass.config_entries.async_add_subentry(entry, subentry)
    return subentry


async def test_async_setup_entry_creates_device_and_cover_with_stable_id(
    hass: HomeAssistant,
) -> None:
    """The device registry's identity - and the entity's own device_id,
    which its DeviceInfo is keyed on - must come from the subentry's own
    unique_id, never from the raw command device_id that is only used to
    actually transmit. A second, incomplete subentry (no command identity
    at all) must be silently skipped rather than crashing setup for every
    other blind.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    blind_subentry = _add_blind_subentry(hass, entry, unique_id="blind-uuid-1")
    _add_blind_subentry(
        hass,
        entry,
        unique_id=None,
        title="Incomplete Blind",
        data={CONF_OPEN_TIME: 20.0, CONF_CLOSE_TIME: 18.0},
    )
    added_entities: list[Any] = []
    async_add_entities = Mock(
        side_effect=lambda entities, **kwargs: added_entities.extend(entities)
    )

    await async_setup_entry(hass, entry, async_add_entities)

    assert len(added_entities) == 1
    cover = added_entities[0]
    assert isinstance(cover, SchellenbergCover)
    # The stable, device-registry-facing ID is the subentry's own unique_id...
    assert cover._device_id == "blind-uuid-1"
    # ...never the raw RF identity, which is only ever used to transmit.
    assert cover._command_device_id == "ABCDEF"
    assert cover._command_enum == "10"
    # Needed by _persist_last_confirmed_position() to find its way back to
    # this exact subentry later - see that method in cover.py.
    assert cover._config_subentry_id == blind_subentry.subentry_id
    api.register_entity.assert_called_once_with(
        "ABCDEF",
        "10",
        "Living Room Blind",
        command_device_id="ABCDEF",
        command_enum="10",
        secondary_status_identities=(),
    )
    device_registry = dr.async_get(hass)
    device = async_get_device_by_identifier_compat(
        device_registry, (DOMAIN, "blind-uuid-1"), entry.entry_id
    )
    assert device is not None
    assert device.name == "Living Room Blind"
    assert (
        async_get_device_by_identifier_compat(
            device_registry, (DOMAIN, "ABCDEF"), entry.entry_id
        )
        is None
    )


async def test_persist_last_confirmed_position_writes_to_the_subentry(
    hass: HomeAssistant,
) -> None:
    """A durable confirmed-position call site's new_position must land on
    this blind's own subentry as CONF_LAST_CONFIRMED_POSITION - the
    backup async_added_to_hass() falls back to when Home Assistant's own
    restore_state has nothing (see that constant's own comment in
    const.py).
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    subentry = _add_blind_subentry(hass, entry)
    cover = _build_cover(
        hass,
        api,
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry.subentry_id,
    )

    cover._persist_last_confirmed_position(42)

    assert cover._last_confirmed_position_from_config == 42
    assert (
        entry.subentries[subentry.subentry_id].data[CONF_LAST_CONFIRMED_POSITION] == 42
    )


async def test_persist_last_confirmed_position_is_a_noop_when_unchanged(
    hass: HomeAssistant,
) -> None:
    """Called on every durable confirmed position, not just on a genuine
    change - must not touch the subentry at all when the value already
    matches, rather than issuing a redundant update on every confirmed
    stop.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    subentry = _add_blind_subentry(hass, entry, data={CONF_LAST_CONFIRMED_POSITION: 42})
    cover = _build_cover(
        hass,
        api,
        config_entry_id=entry.entry_id,
        config_subentry_id=subentry.subentry_id,
        device_data={CONF_LAST_CONFIRMED_POSITION: 42},
    )
    original_subentry = entry.subentries[subentry.subentry_id]

    cover._persist_last_confirmed_position(42)

    # Still the exact same subentry object - async_update_subentry()
    # replaces it with a new one, so this proves no write happened, not
    # just that the value coincidentally stayed the same.
    assert entry.subentries[subentry.subentry_id] is original_subentry


async def test_persist_last_confirmed_position_is_a_noop_without_a_subentry_id(
    hass: HomeAssistant,
) -> None:
    """A SchellenbergCover built without config_entry_id/config_subentry_id
    (as most tests in this file do) must not crash trying to look either
    up - there is simply nothing to persist to.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)

    cover._persist_last_confirmed_position(42)  # must not raise

    assert cover._last_confirmed_position_from_config is None


async def test_async_setup_entry_nulls_a_stale_status_identity_when_source_is_unknown(
    hass: HomeAssistant,
) -> None:
    """Regression guard: a stale status identity left over from before
    the source went unconfirmed must not be read back as live.

    identities.py's resolve_blind_identities() - the canonical logic for
    this exact resolution, shared by config_flow.py's developer-tools
    diagnostics step and diagnostics.py's own dump - treats
    CONF_STATUS_IDENTITY_SOURCE == STATUS_IDENTITY_SOURCE_UNKNOWN as "no
    confirmed primary status identity", regardless of whatever
    CONF_STATUS_DEVICE_ID/CONF_STATUS_ENUM values are still sitting in the
    subentry's data from before it became unconfirmed. async_setup_entry()
    used to read those stale fields back out instead, so api.
    register_entity() below would have briefly (re-)registered this
    blind's old, no-longer-trusted status identity on every reload - not
    reachable through the current UI (every write path already clears
    these fields together), only with hand-edited or legacy config data,
    which is exactly what this test constructs.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    _add_blind_subentry(
        hass,
        entry,
        unique_id="blind-uuid-1",
        data={
            CONF_DEVICE_ID: "ABCDEF",
            CONF_DEVICE_ENUM: "10",
            CONF_STATUS_DEVICE_ID: "FEDCBA",
            CONF_STATUS_ENUM: "20",
            CONF_STATUS_IDENTITY_SOURCE: STATUS_IDENTITY_SOURCE_UNKNOWN,
            CONF_OPEN_TIME: 20.0,
            CONF_CLOSE_TIME: 18.0,
        },
    )
    async_add_entities = Mock()

    await async_setup_entry(hass, entry, async_add_entities)

    api.register_entity.assert_called_once_with(
        None,
        None,
        "Living Room Blind",
        command_device_id="ABCDEF",
        command_enum="10",
        secondary_status_identities=(),
    )


async def test_async_setup_entry_resyncs_device_registry_name_and_model_on_edit(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing a blind's name or status identity (config_flow.py's "edit"
    form, via async_update_and_abort() -> the entry-update listener's
    async_reload() -> this same async_setup_entry() running again) must
    update the already-existing device registry entry's name/model to
    match. Before this fix, device_registry.async_get_or_
    create()'s name=/model= kwargs were only ever honored on the device's
    very first creation; every later call found the device already
    existing and left its name/model exactly as first registered, forever,
    regardless of how many times the blind was "renamed" through that
    form. The reload trigger itself is already covered by test_init.py;
    this test is only about what async_setup_entry() does once it runs.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    subentry = _add_blind_subentry(
        hass, entry, unique_id="blind-uuid-1", title="Old Name"
    )

    await async_setup_entry(hass, entry, Mock())

    device_registry = dr.async_get(hass)
    device = async_get_device_by_identifier_compat(
        device_registry, (DOMAIN, "blind-uuid-1"), entry.entry_id
    )
    assert device is not None
    assert device.name == "Old Name"
    original_model = device.model

    # Simulate async_step_edit's commit: a new title, plus a changed status
    # identity (which feeds into the device's `model` string).
    updated_data = dict(entry.subentries[subentry.subentry_id].data)
    updated_data[CONF_STATUS_DEVICE_ID] = "112233"
    updated_data[CONF_STATUS_ENUM] = "05"
    hass.config_entries.async_update_subentry(
        entry,
        entry.subentries[subentry.subentry_id],
        title="New Name",
        data=updated_data,
    )

    await async_setup_entry(hass, entry, Mock())

    device = async_get_device_by_identifier_compat(
        device_registry, (DOMAIN, "blind-uuid-1"), entry.entry_id
    )
    assert device is not None
    assert device.name == "New Name"
    assert device.model != original_model

    # A third run with nothing changed since must leave the registry
    # alone - most reloads are plain HA restarts, not edits, and firing a
    # device-registry update event every time would be needless churn.
    update_spy = Mock(wraps=device_registry.async_update_device)
    monkeypatch.setattr(device_registry, "async_update_device", update_spy)

    await async_setup_entry(hass, entry, Mock())

    update_spy.assert_not_called()


async def test_async_setup_entry_migrates_a_legacy_entity_unique_id(
    hass: HomeAssistant,
) -> None:
    """Before blinds had their own stable per-blind unique_id, a cover's
    entity-registry unique_id was "schellenberg_<raw device_id>". An
    installation upgrading from that era must not end up with a duplicate,
    disconnected entity - the existing registry entry is migrated onto the
    new f"{DOMAIN}_blind_<blind_id>" unique_id in place instead.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    blind = _add_blind_subentry(hass, entry, unique_id="ABCDEF")
    entity_registry = er.async_get(hass)
    legacy_entry = entity_registry.async_get_or_create(
        "cover", DOMAIN, "schellenberg_ABCDEF", config_entry=entry
    )
    expected_unique_id = f"{DOMAIN}_blind_{blind.subentry_id}"

    await async_setup_entry(hass, entry, Mock())

    assert (
        entity_registry.async_get_entity_id("cover", DOMAIN, "schellenberg_ABCDEF")
        is None
    )
    migrated_entity_id = entity_registry.async_get_entity_id(
        "cover", DOMAIN, expected_unique_id
    )
    assert migrated_entity_id == legacy_entry.entity_id
    assert (
        entity_registry.entities[legacy_entry.entity_id].config_subentry_id
        == blind.subentry_id
    )


async def test_async_setup_entry_marks_first_time_setup_as_newly_registered_entity(
    hass: HomeAssistant,
) -> None:
    """A blind whose stable unique_id has never been registered before -
    the ordinary case the very first time it is set up, right after
    pairing - is marked is_newly_registered_entity=True, so
    async_added_to_hass() knows a restored HA state found under this
    (freshly assigned) entity_id can only be stale leftover data, never
    this blind's own history. See
    test_added_to_hass_prefers_initial_position_for_newly_registered_entity
    above for why that distinction matters.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    _add_blind_subentry(hass, entry, unique_id="ABCDEF")
    added_entities: list[Any] = []
    async_add_entities = Mock(
        side_effect=lambda entities, **kwargs: added_entities.extend(entities)
    )

    await async_setup_entry(hass, entry, async_add_entities)

    assert len(added_entities) == 1
    assert added_entities[0]._is_newly_registered_entity is True


async def test_async_setup_entry_marks_a_legacy_migrated_blind_as_newly_registered(
    hass: HomeAssistant,
) -> None:
    """The legacy-unique_id migration case (see
    test_async_setup_entry_migrates_a_legacy_entity_unique_id above) is
    itself a form of first-time setup for this blind_id's *stable*
    unique ID - it must also be marked is_newly_registered_entity=True,
    not just the "nothing existed at all" case covered by the sibling
    test above. The entity_id it inherits here carries whatever state
    was last restored under the old unique_id, which belongs to that
    earlier pairing episode, not to this blind.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    _add_blind_subentry(hass, entry, unique_id="ABCDEF")
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "cover", DOMAIN, "schellenberg_ABCDEF", config_entry=entry
    )
    added_entities: list[Any] = []
    async_add_entities = Mock(
        side_effect=lambda entities, **kwargs: added_entities.extend(entities)
    )

    await async_setup_entry(hass, entry, async_add_entities)

    assert len(added_entities) == 1
    assert added_entities[0]._is_newly_registered_entity is True


async def test_async_setup_entry_marks_existing_blind_as_not_newly_registered(
    hass: HomeAssistant,
) -> None:
    """A blind whose stable unique_id is already in the entity registry -
    the ordinary case on every reload after its first setup, triggered by
    some *other* blind being paired, removed, or recalibrated - must be
    marked is_newly_registered_entity=False, so async_added_to_hass()
    trusts this blind's own restored HA state over its own (possibly
    years-old) CONF_INITIAL_POSITION instead of snapping back to it on
    every unrelated reload.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    blind = _add_blind_subentry(hass, entry, unique_id="ABCDEF")
    expected_unique_id = f"{DOMAIN}_blind_{blind.subentry_id}"
    entity_registry = er.async_get(hass)
    existing_entry = entity_registry.async_get_or_create(
        "cover", DOMAIN, expected_unique_id, config_entry=entry
    )
    added_entities: list[Any] = []
    async_add_entities = Mock(
        side_effect=lambda entities, **kwargs: added_entities.extend(entities)
    )

    await async_setup_entry(hass, entry, async_add_entities)

    assert len(added_entities) == 1
    assert added_entities[0]._is_newly_registered_entity is False
    # Unchanged - this already-registered entry is reused, not migrated.
    assert (
        entity_registry.async_get_entity_id("cover", DOMAIN, expected_unique_id)
        == existing_entry.entity_id
    )


async def test_async_setup_entry_ignores_a_non_hub_entry(hass: HomeAssistant) -> None:
    """A config entry with no serial port belongs to some other platform -
    cover setup must leave the registries and the api alone for it.
    """
    api = MagicMock()
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = api
    async_add_entities = Mock()

    await async_setup_entry(hass, entry, async_add_entities)

    async_add_entities.assert_not_called()
    api.register_entity.assert_not_called()


async def test_async_setup_entry_does_nothing_with_no_saved_blinds(
    hass: HomeAssistant,
) -> None:
    """A freshly added hub with no blinds taught yet must not crash or
    create anything - there is simply nothing to set up.
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    async_add_entities = Mock()

    await async_setup_entry(hass, entry, async_add_entities)

    async_add_entities.assert_not_called()
    api.register_entity.assert_not_called()


# ---------------------------------------------------------------------------
# Position-tracking shutdown/cleanup: _async_handle_hass_stop,
# async_will_remove_from_hass, _async_shutdown_position_tracking, and
# _async_cancel_position_tracking. These run whenever Home Assistant stops
# or the entity is removed/reloaded while a blind is mid-move, and must
# never leave the background tracking task running, or let a failure in
# it escape and break shutdown for every other entity.
# ---------------------------------------------------------------------------


async def test_shutdown_position_tracking_is_a_no_op_with_nothing_running(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)

    await cover._async_shutdown_position_tracking("no tracking active")

    cover.async_write_ha_state.assert_not_called()  # type: ignore[attr-defined]
    assert cover._position_update_task is None


async def test_shutdown_position_tracking_snapshots_and_cancels_the_running_task(
    hass: HomeAssistant,
) -> None:
    """A live tracking task must be snapshotted - a final position update
    and a state write, so the UI reflects where the blind actually stopped
    - and then actually cancelled, not just forgotten, so it cannot keep
    running or writing state after shutdown.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    task = asyncio.ensure_future(asyncio.sleep(100))
    cover._position_update_task = task

    await cover._async_shutdown_position_tracking("test reason")

    cover.async_write_ha_state.assert_called_once()  # type: ignore[attr-defined]
    assert task.cancelled()
    assert cover._position_update_task is None


async def test_shutdown_position_tracking_skips_the_state_write_without_an_entity_id(
    hass: HomeAssistant,
) -> None:
    """A cover with no entity_id yet was never actually added to hass;
    writing state for it would raise, so the snapshot must skip that
    write while still cancelling the task.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover.entity_id = None  # type: ignore[assignment]
    task = asyncio.ensure_future(asyncio.sleep(100))
    cover._position_update_task = task

    await cover._async_shutdown_position_tracking("test reason")

    cover.async_write_ha_state.assert_not_called()  # type: ignore[attr-defined]
    assert task.cancelled()


async def test_cancel_position_tracking_swallows_a_non_cancellation_exception(
    hass: HomeAssistant,
) -> None:
    """A tracking task that converts its own cancellation into a different
    exception must not be allowed to escape and break shutdown for every
    other entity - it is logged and swallowed instead.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)

    async def _stubborn_loop() -> None:
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            raise RuntimeError("boom") from None

    task = asyncio.ensure_future(_stubborn_loop())
    await asyncio.sleep(0)  # let it reach the sleep before cancelling it
    cover._position_update_task = task

    await cover._async_cancel_position_tracking("test reason")

    assert task.done()
    assert cover._position_update_task is None


async def test_handle_hass_stop_delegates_to_shutdown_with_its_own_reason(
    hass: HomeAssistant,
) -> None:
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._async_shutdown_position_tracking = AsyncMock()  # type: ignore[method-assign]

    await cover._async_handle_hass_stop(Mock())

    cover._async_shutdown_position_tracking.assert_awaited_once_with(
        "Home Assistant stopping"
    )


async def test_will_remove_from_hass_shuts_down_tracking_then_calls_super(
    hass: HomeAssistant,
) -> None:
    """async_will_remove_from_hass must shut down tracking under its own
    reason and still chain up to the base class afterwards (a no-op here,
    but skipping it would silently drop any cleanup a future Home
    Assistant release adds to it).
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    cover._async_shutdown_position_tracking = AsyncMock()  # type: ignore[method-assign]

    await cover.async_will_remove_from_hass()

    cover._async_shutdown_position_tracking.assert_awaited_once_with(
        "entity removal or entry unload"
    )


async def test_will_remove_from_hass_cancels_this_devices_in_flight_move(
    hass: HomeAssistant,
) -> None:
    """Regression: removing a blind's own subentry/
    device used to leave any in-flight control_blind_with_retry() loop for
    it running untouched - still able to transmit a real RF command, or
    process a stray ack, for a blind Home Assistant no longer has an
    entity for - until the *subsequent* full hub reload's unload phase
    eventually reached disconnect(), hub-wide. cancel_pending_move() is
    the same per-device mechanism async_stop_cover() already uses (see its
    own docstring in api.py); this proves async_will_remove_from_hass()
    now also calls it, for this entity's own _command_device_id, and
    before shutting down position tracking.
    """
    api = MagicMock()
    cover = _build_cover(hass, api)
    call_order: list[str] = []
    api.cancel_pending_move.side_effect = lambda _device_id, _device_enum: (
        call_order.append("cancel_pending_move")
    )
    cover._async_shutdown_position_tracking = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _reason: call_order.append(
            "_async_shutdown_position_tracking"
        )
    )

    await cover.async_will_remove_from_hass()

    api.cancel_pending_move.assert_called_once_with("ABCDEF", "10")
    assert call_order == ["cancel_pending_move", "_async_shutdown_position_tracking"]


# ---------------------------------------------------------------------------
# SchellenbergGroupCover (GimpArm/schellenberg_usb#117): a group cover sends
# exactly one frame per action to its shared identity, through api.control_
# blind_with_retry()/control_blind_stop() with resends disabled (move_resends=
# 0/stop_resends=0) - not the plain, unlocked control_blind(), and not
# control_blind_exclusive() either (tried first, then found insufficient -
# see SchellenbergGroupCover's own class docstring) - and never touching any
# member cover's own tracked position (that still only ever changes through
# that member's own SchellenbergCover instance, via the group-key-frame
# recognition api.py/this file's own test_real_group_key_frame_on_primary_
# identity_drives_full_tracking above already covers independently).
# ---------------------------------------------------------------------------


def _build_group_cover(hass: HomeAssistant, api: Any) -> SchellenbergGroupCover:
    cover = SchellenbergGroupCover(
        api=api,
        subentry_id="group123",
        group_name="Küche",
        group_device_id="7953a7",
        group_enum="03",
    )
    cover.hass = hass
    cover.async_write_ha_state = MagicMock()  # type: ignore[method-assign, misc]
    return cover


async def test_group_cover_open_cancels_pending_then_sends_via_control_blind_with_retry(
    hass: HomeAssistant,
) -> None:
    """Goes through cancel_pending_move() then control_blind_with_retry() -
    not the plain, unlocked control_blind() this class used to call
    directly, and not control_blind_exclusive() either (tried first, then
    found insufficient - see SchellenbergGroupCover's own class docstring
    for why) - traced from a real installation where a group write could
    collide on the wire with another blind on the same hub's own
    individual move or stop still in flight.

    move_resends=0 is asserted explicitly here too - regression, found in
    review: control_blind_with_retry() otherwise fires
    MOVE_COMMAND_EXTRA_RESENDS (api.py/const.py) additional writes of its
    own in the background, with no echo ever available to skip them
    early for this entity's own shared, non-motor identity (see
    async_open_cover()'s own docstring) - silently sending this command
    up to three times instead of the exactly one this class is built to
    send.
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_group_cover(hass, api)
    assert cover._attr_is_closed is None

    await cover.async_open_cover()

    api.cancel_pending_move.assert_called_once_with("7953A7", "03")
    api.control_blind_with_retry.assert_awaited_once_with(
        "03", CMD_UP, device_id="7953A7", source="cover", move_resends=0
    )
    assert cover._attr_is_closed is False
    cover.async_write_ha_state.assert_called_once_with()


async def test_group_cover_close_cancels_pending_then_sends_via_control_blind_retry(
    hass: HomeAssistant,
) -> None:
    """Mirrors test_group_cover_open_cancels_pending_then_sends_via_
    control_blind_with_retry above for the close direction - found in
    review: this class had no test that actually checked async_close_
    cover()'s own command or arguments (CMD_DOWN, cancel_pending_move()
    called first, move_resends=0), only a successful-open test and a
    write-failure test exercised via async_close_cover() for its raised-
    error path alone.
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=True)
    cover = _build_group_cover(hass, api)
    assert cover._attr_is_closed is None

    await cover.async_close_cover()

    api.cancel_pending_move.assert_called_once_with("7953A7", "03")
    api.control_blind_with_retry.assert_awaited_once_with(
        "03", CMD_DOWN, device_id="7953A7", source="cover", move_resends=0
    )
    assert cover._attr_is_closed is True
    cover.async_write_ha_state.assert_called_once_with()


async def test_group_cover_failed_write_never_claims_a_state_change(
    hass: HomeAssistant,
) -> None:
    """A write that never reached the wire (control_blind_with_retry()
    returning False - stick disconnected, pairing active, ...) must not
    optimistically report "closed" for a close that never actually
    happened - and, found in review, must actually surface the failure to
    whoever called the service instead of silently doing nothing,
    matching every other cover in this integration's own open/close/stop
    failure handling.
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_with_retry = AsyncMock(return_value=False)
    api.transmit_block_reason = None
    cover = _build_group_cover(hass, api)

    with pytest.raises(HomeAssistantError):
        await cover.async_close_cover()

    assert cover._attr_is_closed is None


async def test_group_cover_open_does_not_send_after_a_stop_won_the_lock_race(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> None:
    """Regression (K1, found in review), for the group identity specifically.

    Mirrors test_control_blind_with_retry_rechecks_cancellation_right_
    before_the_write in test_api.py, driven through the real group cover
    entry point instead of calling control_blind_with_retry() directly -
    confirms the same api.py-level fix also protects this class, which
    shares its exact (device_id, enum) identity with every other write
    through the same retry machinery (see this class's own docstring).
    Uses the real connected_api, not a MagicMock, so the actual shared
    _move_lock is exercised rather than a mocked control_blind_with_
    retry() that could never reproduce this race in the first place.

    No HomeAssistantError expected, and self._attr_is_closed left
    untouched - updated in review (N3/N7): control_blind_with_retry()
    now raises MoveCancelled for exactly this case, and this class's own
    async_open_cover() catches it and returns quietly rather than
    reusing its genuine-failure handling for an abort the stop itself
    asked for. An earlier version of this test asserted the opposite
    (HomeAssistantError raised) - that was itself the bug this fix
    closes, not the behavior to preserve.
    """
    group_cover = _build_group_cover(hass, connected_api)
    # Stands in for another blind's own move/stop still occupying the
    # lock - the group cover's own acquire() below must genuinely queue.
    await connected_api._move_lock.acquire()

    task = asyncio.ensure_future(group_cover.async_open_cover())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()
    assert written(connected_api) == []

    # Registers this exact identity's own cancellation - what a stop's
    # own control_blind_stop()/cancel_pending_move() would do - while the
    # group cover's own call is still only queued for the lock.
    connected_api.cancel_pending_move("7953A7", "03")

    # The lock becomes free, as it would the instant that stop's own call
    # released it, with nobody else left queued ahead of the group cover.
    connected_api._move_lock.release()

    await asyncio.wait_for(task, timeout=1)
    assert written(connected_api) == []
    assert group_cover._attr_is_closed is None


async def test_group_cover_stop_cancels_pending_then_sends_via_control_blind_stop(
    hass: HomeAssistant,
) -> None:
    """Goes through cancel_pending_move() then control_blind_stop() - the
    same priority-queued, bounded-budget stop path an individual blind's
    own async_stop_cover() uses - not control_blind_with_retry() (never
    appropriate for a stop) or control_blind_exclusive() (un-retried; see
    SchellenbergGroupCover's own class docstring for why that alone was
    not enough). Previously had zero test coverage at all - found in
    review.

    stop_resends=0 is asserted too - the identical regression as
    async_open_cover()'s own move_resends=0 (see that test's own
    docstring): control_blind_stop() otherwise fires STOP_COMMAND_EXTRA_
    RESENDS unconditionally for this entity's own shared, non-motor
    identity.
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.CONFIRMED)
    cover = _build_group_cover(hass, api)

    await cover.async_stop_cover()

    api.cancel_pending_move.assert_called_once_with("7953A7", "03")
    api.control_blind_stop.assert_awaited_once_with(
        "03", device_id="7953A7", source="cover", stop_resends=0
    )
    cover.async_write_ha_state.assert_called_once_with()  # type: ignore[attr-defined]


async def test_group_cover_stop_unconfirmed_is_not_treated_as_a_failure(
    hass: HomeAssistant,
) -> None:
    """UNCONFIRMED still means a write went out, same as for an
    individual blind's own manual stop - only FAILED is a real failure
    (see async_stop_cover()'s own docstring).
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.UNCONFIRMED)
    cover = _build_group_cover(hass, api)

    await cover.async_stop_cover()  # Must not raise.


async def test_group_cover_stop_failure_is_surfaced(hass: HomeAssistant) -> None:
    """A stop command never confirmed as reaching the stick must raise,
    matching every other cover's own open/close/stop failure handling.
    """
    api = MagicMock()
    api.cancel_pending_move = MagicMock()
    api.control_blind_stop = AsyncMock(return_value=StopOutcome.FAILED)
    api.transmit_block_reason = None
    cover = _build_group_cover(hass, api)

    with pytest.raises(HomeAssistantError):
        await cover.async_stop_cover()


async def test_group_cover_never_touches_a_member_blinds_own_tracked_position(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> None:
    """The real, accurate position of each member shutter stays owned by
    that shutter's own SchellenbergCover entity - a group cover's own
    write only ever reaches members indirectly, through the group-key
    frame it provokes on the real RF channel (not simulated here; see
    test_real_group_key_frame_colliding_primary_secondary_labels_as_primary
    above for that path) - never by this entity reaching into a member's
    own state directly.
    """
    connected_api.register_entity(
        "7953A7",
        "33",
        "Küchenrolladen 2",
        command_device_id="7953A7",
        command_enum="33",
    )
    member = _build_cover(
        hass,
        connected_api,
        device_id="7953A7",
        device_enum="33",
        device_name="Küchenrolladen 2",
    )
    member._attr_current_cover_position = 42
    group_cover = _build_group_cover(hass, connected_api)
    # Only the write primitive is replaced - real position tracking on
    # the member cover above is untouched, which is this test's own
    # point. Avoids control_blind_with_retry()'s real, open-ended
    # (MOVE_ACK_TIMEOUT-per-attempt, 30s-budget) retry loop against this
    # fixture's own transport, which is connected but never answers (see
    # connected_api's own docstring) - a plain MagicMock api (as every
    # other group-cover test above uses) would not exercise that loop in
    # the first place.
    connected_api.cancel_pending_move = MagicMock()  # type: ignore[method-assign]
    connected_api.control_blind_with_retry = AsyncMock(  # type: ignore[method-assign]
        return_value=True
    )

    await group_cover.async_close_cover()

    # The group cover's own write is a cancel_pending_move() +
    # control_blind_with_retry() call pair with no knowledge of - or
    # effect on - any member entity object.
    assert member._attr_current_cover_position == 42


async def test_async_setup_entry_creates_group_cover_from_group_subentry(
    hass: HomeAssistant,
) -> None:
    """async_setup_entry() must also turn a saved SUBENTRY_TYPE_GROUP
    subentry into one SchellenbergGroupCover, alongside every blind
    subentry it already turns into a SchellenbergCover (see the section
    above this one in the file).
    """
    api = MagicMock()
    entry = _build_hub_entry(hass, api)
    _add_blind_subentry(hass, entry)
    group_subentry = ConfigSubentry(
        data=MappingProxyType(
            {
                CONF_GROUP_NAME: "Küche",
                CONF_GROUP_MEMBERS: ["irrelevant-for-this-test"],
                CONF_GROUP_DEVICE_ID: "7953A7",
                CONF_GROUP_ENUM: "03",
            }
        ),
        subentry_type=SUBENTRY_TYPE_GROUP,
        title="Küche",
        unique_id="group_subentry_1",
    )
    hass.config_entries.async_add_subentry(entry, group_subentry)

    added_entities: list[Any] = []

    def _capture(entities: Any, **_kwargs: Any) -> None:
        added_entities.extend(entities)

    async_add_entities = MagicMock(side_effect=_capture)
    await async_setup_entry(hass, entry, async_add_entities)

    group_covers = [e for e in added_entities if isinstance(e, SchellenbergGroupCover)]
    assert len(group_covers) == 1
    assert group_covers[0]._group_device_id == "7953A7"
    assert group_covers[0]._group_enum == "03"
    assert (
        group_covers[0]._attr_unique_id
        == f"{DOMAIN}_group_{group_subentry.subentry_id}"
    )

    # The device-registry entry's "model" must go through
    # runtime_translation_text.py's "device_model_group" key, not a
    # hard-coded English literal - found and fixed in review (the same
    # translated-at-runtime mechanism a blind's own device model already
    # uses via "device_model_motor").
    device_registry = dr.async_get(hass)
    device = async_get_device_by_identifier_compat(
        device_registry,
        (DOMAIN, f"group_{group_subentry.subentry_id}"),
        entry.entry_id,
    )
    assert device is not None
    # Assert against the live runtime-translated value, not a duplicated
    # literal - a hard-coded string here could still pass even if cover.py
    # stopped going through runtime_translation_text() entirely (found in
    # review).
    assert device.model == runtime_translation_text(hass, "device_model_group")
