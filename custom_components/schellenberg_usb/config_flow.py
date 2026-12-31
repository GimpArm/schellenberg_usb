"""Config flow for Schellenberg USB integration.

Imports `probatio` (not `voluptuous`) for schema validation - see
`__init__.py`'s own docstring and import comment for why.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import Any, cast

# See __init__.py's own import comment for why probatio replaces
# voluptuous here.
import probatio
from homeassistant import config_entries
from homeassistant.config_entries import (
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.usb import UsbServiceInfo

from .api import check_serial_port
from .blind_id import generate_blind_id
from .const import (
    CMD_STOP,
    CMD_UP,
    CONF_BLIND_ID,
    CONF_CLOSE_TIME,
    CONF_CLOSE_TIME_SECONDS,
    CONF_COMMAND_DEVICE_ID,
    CONF_COMMAND_ENUM,
    CONF_DEVICE_ENUM,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_ENUM,
    CONF_GROUP_MEMBER_NAMES,
    CONF_GROUP_MEMBERS,
    CONF_GROUP_NAME,
    CONF_INITIAL_POSITION,
    CONF_INVERT_DIRECTION,
    CONF_LAST_CALIBRATION,
    CONF_MOVE_RESEND_DELAY,
    CONF_MOVE_RESENDS,
    CONF_OPEN_TIME,
    CONF_OPEN_TIME_SECONDS,
    CONF_SECONDARY_STATUS_IDENTITIES,
    CONF_SERIAL_PORT,
    CONF_STATUS_DEVICE_ID,
    CONF_STATUS_ENUM,
    CONF_STATUS_IDENTITY_SOURCE,
    CONF_STOP_RESEND_DELAY,
    CONF_STOP_RESENDS,
    DEFAULT_TRAVEL_TIME_SECONDS,
    DOMAIN,
    MOVE_COMMAND_EXTRA_RESENDS,
    MOVE_COMMAND_RESEND_DELAY_SECONDS,
    STATUS_IDENTITY_SOURCE_CALIBRATION,
    STATUS_IDENTITY_SOURCE_MANUAL,
    STATUS_IDENTITY_SOURCE_REMOTE_DISCOVERY,
    STATUS_IDENTITY_SOURCE_UNKNOWN,
    STOP_COMMAND_EXTRA_RESENDS,
    STOP_COMMAND_RESEND_DELAY_SECONDS,
    SUBENTRY_TYPE_BLIND,
    SUBENTRY_TYPE_GROUP,
    TEST_COMMAND_DELAY,
    resolve_direction_command,
)
from .identities import (
    StatusIdentity,
    format_status_identities,
    normalize_status_identities,
    normalize_status_identity,
    parse_status_identities_text,
    reserve_group_enum,
    resolve_blind_identities,
    serialize_status_identities,
)
from .options_flow import SchellenbergOptionsFlowHandler
from .options_flow_calibration import CalibrationFlowHandler
from .runtime_translation_text import (
    runtime_translation_text as _runtime_translation_text,
)
from .runtime_translation_text import translate_block_reason as _translate_block_reason
from .runtime_translation_text import translate_phrase as _translate_phrase
from .runtime_translation_text import (
    translate_position_detail as _translate_position_detail,
)
from .runtime_translation_text import yes_no as _yes_no

_LOGGER = logging.getLogger(__name__)

# A plain list of step ids - NOT a dict. async_show_menu() resolves a
# list's labels from strings.json/translations for every language this
# integration ships (de/en/es/fr), the same way every other menu in this
# file does. A dict (the previous form of this constant) is displayed with
# its *values* used verbatim as hardcoded, untranslated English labels,
# which silently ignored the fully translated de/es/fr menu_options that
# already existed for this exact step in every strings/translation file.
DEVELOPER_TOOLS_MENU_OPTIONS = [
    "test_open",
    "test_close",
    "test_stop",
    "discover_status",
    "set_position_open",
    "set_position_closed",
    "set_position_manual",
    "reset_stick",
    "copy_diagnostics",
    "teach_motor",
    "send_raw_command",
]


class SchellenbergUsbConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Schellenberg USB."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get the options flow for this handler."""
        return SchellenbergOptionsFlowHandler()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: config_entries.ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return subentries supported by this integration."""
        # Use constant for subentry type so strings/json and code stay in sync
        return {
            SUBENTRY_TYPE_BLIND: SchellenbergPairingSubentryFlow,
            SUBENTRY_TYPE_GROUP: SchellenbergGroupSubentryFlow,
        }

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_port: str | None = None
        self._discovered_title: str | None = None
        self._discovered_unique: str | None = None

    # -------------------------
    # USER-INITIATED FLOW
    # -------------------------
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step started by the user."""
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_SERIAL_PORT]
            try:
                await self.hass.async_add_executor_job(check_serial_port, port)

                # Use the port path as the unique ID when set up manually.
                await self.async_set_unique_id(port, raise_on_progress=False)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"Schellenberg USB ({port})", data=user_input
                )
            except (OSError, TimeoutError):
                errors["base"] = "cannot_connect"
                _LOGGER.error("Failed to connect to serial port %s", port)
            except AbortFlow:
                # _abort_if_unique_id_configured() signals "already
                # configured" by raising this - let it propagate instead of
                # it being swallowed as an "unknown error" below.
                raise
            except Exception:
                errors["base"] = "unknown"
                _LOGGER.exception("An unexpected error occurred")

        return self._form_schema(errors, default_port="/dev/ttyUSB0")

    # -------------------------
    # USB DISCOVERY FLOW
    # -------------------------
    async def async_step_usb(self, discovery_info: UsbServiceInfo) -> ConfigFlowResult:
        """Handle a USB-subsystem discovery of a possible Schellenberg stick.

        Derives the most stable identifier available (serial number if
        the OS reports one, else a vid:pid:device fallback) and uses
        it to deduplicate against an already-configured entry, updating
        its stored port if the OS now maps the same device differently.
        Otherwise stashes the discovered port/title and continues on
        to the confirmation step.
        """
        # Try to get the most stable unique identifier we can (serial
        # number if present).
        unique = getattr(discovery_info, "serial_number", None) or (
            f"{getattr(discovery_info, 'vid', 'unknown')}:"
            f"{getattr(discovery_info, 'pid', 'unknown')}:"
            f"{getattr(discovery_info, 'device', 'unknown')}"
        )

        # Prefer the OS device path for the default value in the confirmation form.
        port = getattr(discovery_info, "device", None)
        manufacturer = getattr(discovery_info, "manufacturer", None) or "Schellenberg"
        description = getattr(discovery_info, "description", None) or "USB device"

        # Save for the confirm step
        self._discovered_port = port
        self._discovered_unique = unique
        self._discovered_title = f"{manufacturer} {description}".strip()

        # Deduplicate if already configured; update the stored port if it changed.
        await self.async_set_unique_id(unique, raise_on_progress=False)
        self._abort_if_unique_id_configured(
            updates={CONF_SERIAL_PORT: port} if port else None
        )

        # Ask for confirmation (and allow editing the port if the host
        # maps it differently)
        return await self.async_step_usb_confirm()

    async def async_step_usb_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm USB-discovered device and create the entry."""
        errors: dict[str, str] = {}

        # If we don't have a port path, let the user supply one.
        default_port = self._discovered_port or "/dev/ttyUSB0"

        if user_input is not None:
            port = user_input[CONF_SERIAL_PORT]
            try:
                await self.hass.async_add_executor_job(check_serial_port, port)

                # unique_id was already set in async_step_usb(),
                # re-assert and create the entry
                await self.async_set_unique_id(
                    self._discovered_unique, raise_on_progress=False
                )
                self._abort_if_unique_id_configured()

                title = self._discovered_title or f"Schellenberg USB ({port})"
                return self.async_create_entry(
                    title=title, data={CONF_SERIAL_PORT: port}
                )
            except (OSError, TimeoutError):
                errors["base"] = "cannot_connect"
                _LOGGER.error("Failed to connect to serial port %s", port)
            except AbortFlow:
                # Same reasoning as async_step_user(): don't let the abort
                # signal be swallowed as an "unknown error" below.
                raise
            except Exception:
                errors["base"] = "unknown"
                _LOGGER.exception("An unexpected error occurred during USB confirm")

        # Mark as confirm-only so the UI shows a simple confirmation experience
        self._set_confirm_only()
        return self._form_schema(
            errors, default_port=default_port, step_id="usb_confirm"
        )

    # -------------------------
    # Helpers
    # -------------------------
    @callback
    def _form_schema(
        self, errors: dict[str, str], default_port: str, step_id: str = "user"
    ) -> ConfigFlowResult:
        """Return a form with a (prefilled) serial port field."""
        return self.async_show_form(
            step_id=step_id,
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_SERIAL_PORT, default=default_port
                    ): selector.TextSelector(),
                }
            ),
            errors=errors,
        )


def _foreign_capture_device_ids(
    entry: Any, *, exclude_subentry_id: str | None = None
) -> frozenset[StatusIdentity]:
    """Collect every *other* blind's own confirmed (device_id, enum) identities.

    Used to scope CalibrationFlowHandler's capture-wide fallback listener
    (options_flow_calibration.py's handle_capture_event) to frames that
    cannot be positively attributed to a different, already-paired blind
    on this same hub - without this, a second blind's RF traffic arriving
    while this one is being paired or recalibrated could silently satisfy
    this one's movement-start/stop wait instead, corrupting the open/close
    time being measured.

    Keyed by the full (device_id, enum) identity, not device_id alone - a
    multi-channel remote's single sender ID can legitimately be the
    command identity of more than one blind (see _registered_devices's
    own comment in api.py's __init__). Excluding by bare device_id would
    wrongly reject the very blind being calibrated/recalibrated whenever
    it happens to share its device_id with another, already-paired blind
    on a different channel - exactly the frames this capture window
    exists to still catch. Found in review.

    Deliberately permissive otherwise: an identity belonging to *nobody*
    yet - including this same blind's own not-yet-discovered or not-yet-
    persisted real status identity - is never excluded by this, since
    that is exactly the ambiguity the capture-wide fallback exists to
    tolerate for a brand-new pairing or a first recalibration (see
    test_differing_status_identity_still_completes_via_capture_signal in
    tests/test_options_flow_calibration.py). Only an identity positively
    claimed by some *other* blind subentry is ever excluded.
    """
    foreign_identities: set[StatusIdentity] = set()
    for other_subentry in entry.subentries.values():
        if other_subentry.subentry_id == exclude_subentry_id:
            continue
        if other_subentry.subentry_type != SUBENTRY_TYPE_BLIND:
            continue
        data = other_subentry.data
        command_identity = normalize_status_identity(
            data.get(CONF_COMMAND_DEVICE_ID) or data.get(CONF_DEVICE_ID, ""),
            data.get(CONF_COMMAND_ENUM) or data.get(CONF_DEVICE_ENUM, ""),
        )
        if command_identity is not None:
            foreign_identities.add(command_identity)
        status_identity = normalize_status_identity(
            data.get(CONF_STATUS_DEVICE_ID, ""), data.get(CONF_STATUS_ENUM, "")
        )
        if status_identity is not None:
            foreign_identities.add(status_identity)
        foreign_identities.update(
            normalize_status_identities(data.get(CONF_SECONDARY_STATUS_IDENTITIES))
        )
    return frozenset(foreign_identities)


def _foreign_capture_known_device_ids(
    entry: Any, *, exclude_subentry_id: str | None = None
) -> frozenset[str]:
    """Collect every *other* blind's own confirmed device_ids, enum dropped.

    A bare-device_id sibling of _foreign_capture_device_ids() above, for
    identities.py's summarize_status_discovery_frames() own known_
    elsewhere_device_ids parameter (threaded through options_flow_
    calibration.py's _finish_calibration_capture() and api.py's
    finish_status_frame_capture()) - see that parameter's own docstring
    for why calibration's primary-status choice needs device_id-only
    matching, unlike _foreign_capture_device_ids()'s own full-identity
    exclusion just above: a multi-channel remote already controlling
    other blinds is still recognizably "that same remote" on a channel/
    enum it has never used before - the very channel this blind's own
    calibration may now be capturing it on - even though that exact
    (device_id, enum) tuple is, by design, not in
    _foreign_capture_device_ids()'s own result.

    exclude_subentry_id matters here for exactly the reason it does in
    _foreign_capture_device_ids(): without it, a blind's own already-
    persisted command identity (e.g. its motor's command device_id, set
    during pairing before calibration ever ran) would make that same
    device_id look "known elsewhere" to its own calibration run and rule
    its own motor out as primary - the opposite of this parameter's
    purpose. Only an *other* blind subentry's device_ids ever count.
    """
    known_device_ids: set[str] = set()
    for other_subentry in entry.subentries.values():
        if other_subentry.subentry_id == exclude_subentry_id:
            continue
        if other_subentry.subentry_type != SUBENTRY_TYPE_BLIND:
            continue
        data = other_subentry.data
        command_identity = normalize_status_identity(
            data.get(CONF_COMMAND_DEVICE_ID) or data.get(CONF_DEVICE_ID, ""),
            data.get(CONF_COMMAND_ENUM) or data.get(CONF_DEVICE_ENUM, ""),
        )
        if command_identity is not None:
            known_device_ids.add(command_identity[0])
        status_identity = normalize_status_identity(
            data.get(CONF_STATUS_DEVICE_ID, ""), data.get(CONF_STATUS_ENUM, "")
        )
        if status_identity is not None:
            known_device_ids.add(status_identity[0])
        for identity in normalize_status_identities(
            data.get(CONF_SECONDARY_STATUS_IDENTITIES)
        ):
            known_device_ids.add(identity[0])
    return frozenset(known_device_ids)


class SchellenbergPairingSubentryFlow(ConfigSubentryFlow):
    """Flow for adding new blind devices as subentries."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the subentry flow's pairing/teaching state.

        Besides the lazily-created `calibration_handler`, the
        `_pending_*` attributes describe a new blind being paired
        (eventually written to a new subentry). See the comments on
        the individual attributes below for the less obvious ones.
        """
        super().__init__()
        self.calibration_handler: CalibrationFlowHandler | None = None
        self._pending_blind_id = generate_blind_id()
        self._pending_device_id: str | None = None
        self._pending_device_enum: str | None = None
        self._pending_device_name: str | None = None
        self._pending_status_device_id: str | None = None
        self._pending_status_enum: str | None = None
        self._pending_secondary_status_identities: list[dict[str, str]] = []
        self._pending_status_identity_source = STATUS_IDENTITY_SOURCE_UNKNOWN
        self._status_discovery_result: dict[str, Any] | None = None
        self._status_discovery_updates_existing = False
        self._pending_open_time: float | None = None
        self._pending_close_time: float | None = None
        # Only ever set by async_step_manual_times() - the one pairing
        # route with no live calibration leg to derive a real ending
        # position from (see that step's own comment), so this is the
        # person's own direct statement of where the blind is sitting
        # right now, not something Home Assistant just confirmed by
        # driving it there. Read back as CONF_INITIAL_POSITION's startup
        # fallback the same way a real calibration's ending position is -
        # see that constant's own comment in cover.py.
        self._pending_initial_position: int | None = None
        self._pending_invert_direction = False
        # Set only by CalibrationFlowHandler.async_step_calibration_complete()
        # (options_flow_calibration.py), for a fresh pairing that went
        # through *live* calibration rather than async_step_manual_times().
        # That branch already has every field a finished subentry needs
        # (open/close time, ending position, CONF_LAST_CALIBRATION, ...)
        # assembled into its own `data` dict - this fully-built dict is
        # stashed here rather than rebuilt from this flow's own
        # `_pending_open_time`/`_pending_close_time`/`_pending_initial_
        # position` (never populated on *this* object for that route; see
        # `_pending_data()`'s own assertions) - so it can route through
        # async_step_discover_status()/async_step_confirm_status_discovery()
        # for a chance at a real primary/secondary status identity before
        # finishing, the same as the manual-times route already does,
        # instead of finishing pairing immediately with no identity
        # discovery attempted at all. Consumed and reset to None the
        # moment confirm_status_discovery() uses it.
        self._pending_finish_data: dict[str, Any] | None = None
        self._pairing_workflow = "pairing"
        # The direction chosen on the test_motor form (see
        # async_step_test_motor()) - "open" or "close" - remembered only so
        # did_motor_move's own description can report back what was just
        # tested. None only before the form has ever been submitted for
        # this blind.
        self._pending_test_direction: str | None = None
        # Sticky per-blind flag: once a retry has happened, the test_motor
        # form keeps showing the retry_notice explaining why it is being
        # shown again - set once, on the first inconclusive attempt. There
        # is no retry limit: the person keeps choosing a direction for as
        # long as they keep confirming, until an attempt both sends
        # successfully and is confirmed to have moved the blind. The one
        # exception: async_step_wrong_motor_reset_notice() clears this back
        # to False after a wrong-motor retry moves pairing to a fresh
        # address, since a fresh address is a fresh start (see that step's
        # own comment).
        self._test_motor_retry_attempted = False
        # Resolved lazily (via runtime_translation_text()) at display time instead of
        # translated here, because self.hass is not attached to a flow
        # handler yet at __init__ time - None means "nothing to report
        # yet", shown as the translated no_test_command placeholder text.
        self._developer_notice: str | None = None

    def _get_calibration_handler(self) -> CalibrationFlowHandler:
        """Return (and lazily create) the calibration flow handler."""
        if self.calibration_handler is None:
            self.calibration_handler = CalibrationFlowHandler(self)
        return self.calibration_handler

    def async_remove(self) -> None:
        """Release a still-open calibration capture the instant this flow
        goes away, instead of leaving it to time out on its own.

        Home Assistant calls this whenever the flow itself is being torn
        down - the person closing the dialog or navigating away being the
        common case - including mid-step, while a calibration leg's own
        form (async_step_calibration_open_instruction/_close_instruction)
        is still standing between the two drives waiting for the person's
        next action. Until now, nothing told CalibrationFlowHandler that
        had happened: _capture_active/_capture_api stayed set exactly as
        if the flow were still there, so the hub-wide status-frame capture
        buffer it had claimed (_start_calibration_capture(), options_flow_
        calibration.py) stayed claimed too - blocking any other blind's
        own calibration or status-discovery flow from claiming it in turn
        - right up until api.py's own STATUS_FRAME_CAPTURE_STALE_TIMEOUT_
        SECONDS staleness reclaim finally let a later claimant steal it.

        _finish_calibration_capture() is already a safe no-op when no
        capture is active (self.calibration_handler._capture_api is None)
        - see its own early return - so this never needs to check capture
        state itself, only that a handler exists at all: calibration_
        handler stays None until _get_calibration_handler() first lazily
        creates it, which a flow removed before ever reaching a
        calibration step never does.

        Deliberately a plain, non-async override despite its own name:
        its only call, _finish_calibration_capture(), is itself
        synchronous, so there is nothing here to await. An `async def`
        version would still run fine at the one real call site either
        way, but mypy flags it regardless - the base FlowHandler.
        async_remove() in Home Assistant's own data_entry_flow.py is
        itself typed as a plain `-> None`, not `Coroutine[Any, Any,
        None]`, so an `async def` override is a Liskov violation as far
        as mypy's --strict override check is concerned. Staying
        non-async here sidesteps that mismatch outright instead of
        suppressing it.
        """
        if self.calibration_handler is not None:
            self.calibration_handler._finish_calibration_capture("flow_removed")

    async def _await_subentry_result(
        self,
        step_coro: Awaitable[ConfigFlowResult | SubentryFlowResult],
    ) -> SubentryFlowResult:
        """Await a calibration step and cast to SubentryFlowResult for mypy."""
        return cast(SubentryFlowResult, await step_coro)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pair a new device - the sole, unified pairing entry point.

        Covers both device-enrollment techniques (teaching the stick
        directly, or onto an already-paired remote's channel) in one
        step, since api.pair_device_and_wait() already listens for either
        technique's own frame regardless of which the person actually
        used - see strings.json's "user" step for the combined
        instructions. Every fresh pairing reaches async_step_name_device()'s
        own menu afterward (calibration_method_choice, below), which offers
        either a motor-test confirmation ("test_motor") or typing in travel
        times directly ("manual_times") - see that step's own docstring for
        why both exist.

        The two techniques are no longer treated as equally immediate,
        though: a frame produced by "teaching onto an already-paired
        remote's channel" shares its device_id with that remote's other,
        already-registered channels, which is indistinguishable at the
        protocol level from that same remote's own unrelated, everyday
        chatter happening to arrive while a *different* motor is being
        paired directly. api.py's pair_device_and_wait() now gives a
        genuinely new device_id (or the motor's own "sl" response) a short
        head start (PAIRING_WEAK_CANDIDATE_GRACE_SECONDS, in const.py) to
        preempt such a same-remote-different-channel frame before
        accepting it - see that constant's own comment, and the "ss" frame
        handler in api.py's _handle_message(), for the full reasoning. In
        practice this step still "just works" for both techniques; the
        grace window only delays, never prevents, a channel-based pairing
        from completing, and only when something else briefly looked like
        a stronger candidate.
        """
        self._pairing_workflow = "pairing"
        return await self._async_pair_device("user", user_input)

    async def _async_pair_device(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        """Pair a device for the single, unified pairing workflow."""
        _LOGGER.debug("Pairing step user input: %s", user_input)
        if user_input is None:
            _LOGGER.info("Showing pairing form")
            return self.async_show_form(
                step_id=step_id, data_schema=probatio.Schema({})
            )

        # Get the hub entry (parent config entry)
        hub_entry = self._get_entry()
        api = hub_entry.runtime_data

        # Initiate pairing and wait for response (up to PAIRING_TIMEOUT, 2 minutes)
        pairing_result = await api.pair_device_and_wait()

        if pairing_result is None:
            # A hub-wide reload triggered by a *different* blind's own
            # subentry add/edit (or the hub unloading/Core stopping, or
            # an explicit stick reset) while this step was still waiting
            # for a device ID would otherwise surface as the exact same
            # "No device responded within 2 minutes" message a genuine
            # timeout gets - correct for a real timeout, misleading for
            # everything else, since nothing about this attempt itself
            # was actually wrong. Checked immediately, with no await in
            # between, so this always reflects the call just above.
            if api.pairing_interrupted_by_disconnect:
                return self.async_abort(reason="pairing_interrupted_by_disconnect")
            return self.async_abort(reason="pairing_timeout")

        # Pairing successful! Store device_id and device_enum in context
        device_id, device_enum = pairing_result
        self._pending_device_id = device_id
        self._pending_device_enum = device_enum
        self._pending_status_device_id = None
        self._pending_status_enum = None
        self._pending_status_identity_source = STATUS_IDENTITY_SOURCE_UNKNOWN
        self._pending_secondary_status_identities = []
        self._pending_device_name = None
        self._pending_finish_data = None
        return await self.async_step_name_device()

    @staticmethod
    def _is_hex_value(value: str, length: int) -> bool:
        """Return whether value is an exact-length hexadecimal string."""
        return len(value) == length and all(
            character in "0123456789ABCDEF" for character in value
        )

    def _pending_data(self) -> dict[str, Any]:
        """Return config-subentry data for the pending blind."""
        assert self._pending_device_id is not None
        assert self._pending_device_enum is not None

        assert self._pending_open_time is not None
        assert self._pending_close_time is not None
        # The only route into this method is async_step_manual_times()'s
        # success branch (via discover_status()/confirm_status_discovery()'s
        # fresh-pairing branch - there is no other caller), which now
        # requires an explicit initial_state answer before it ever lets a
        # person past it, same as _pending_open_time/_pending_close_time
        # just above.
        assert self._pending_initial_position is not None
        data: dict[str, Any] = {
            CONF_BLIND_ID: self._pending_blind_id,
            # Legacy command keys stay populated for backward compatibility.
            CONF_DEVICE_ID: self._pending_device_id,
            CONF_DEVICE_ENUM: self._pending_device_enum,
            CONF_COMMAND_DEVICE_ID: self._pending_device_id,
            CONF_COMMAND_ENUM: self._pending_device_enum,
            CONF_STATUS_IDENTITY_SOURCE: self._pending_status_identity_source,
            CONF_SECONDARY_STATUS_IDENTITIES: list(
                self._pending_secondary_status_identities
            ),
            CONF_OPEN_TIME: self._pending_open_time,
            CONF_CLOSE_TIME: self._pending_close_time,
            CONF_INITIAL_POSITION: self._pending_initial_position,
            CONF_INVERT_DIRECTION: self._pending_invert_direction,
        }
        if (
            self._pending_status_device_id is not None
            and self._pending_status_enum is not None
        ):
            data[CONF_STATUS_DEVICE_ID] = self._pending_status_device_id
            data[CONF_STATUS_ENUM] = self._pending_status_enum
        return data

    def _finish_pairing(
        self, *, title: str, data: dict[str, Any]
    ) -> SubentryFlowResult:
        """Create the subentry for the newly paired blind.

        unique_id combines device_id and device_enum - device_id alone
        would collide with (and abort as already_configured against)
        another channel of the same multi-channel remote already paired as
        its own, separate cover. Found in review.
        """
        return self.async_create_entry(
            title=title,
            data=data,
            unique_id=f"{self._pending_device_id}_{self._pending_device_enum}",
        )

    def _test_motor_placeholders(self) -> dict[str, str]:
        """Build the description placeholders for the test_motor form.

        "device_id", "device_enum", "remote_notice", and "retry_notice"
        are kept as their own placeholders (unchanged from before) purely
        so existing tests can keep asserting on each ingredient directly;
        strings.json's own "description" field no longer references any
        of them. Instead it is just "{test_motor_body}", built here: the
        full explanatory paragraph (same wording as always, now relocated
        into runtime_translation_text.py's "test_motor_notice_template"
        so it can be built conditionally) for a fresh pairing/calibration,
        or an empty string for async_step_test_existing()'s re-test of an
        already-paired blind. That re-test has no pairing step to walk
        the person through and nothing to explain beyond the direction
        question itself (the "data.test_direction" field, shown
        separately and unaffected by this), so showing the same
        remote-control/"complete pairing" paragraph there read as
        boilerplate left over from the original pairing - see this
        method's call site for the workflow check.
        """
        device_id = self._pending_device_id or ""
        device_enum = self._pending_device_enum or ""
        remote_notice = _runtime_translation_text(
            self.hass,
            "test_motor_remote_notice_existing"
            if self._pairing_workflow == "existing"
            else "test_motor_remote_notice_pairing",
        )
        retry_notice = (
            " " + _runtime_translation_text(self.hass, "test_motor_retry_notice")
            if self._test_motor_retry_attempted
            else ""
        )
        test_motor_body = (
            ""
            if self._pairing_workflow == "existing"
            else _runtime_translation_text(
                self.hass,
                "test_motor_notice_template",
                remote_notice=remote_notice,
                device_id=device_id,
                device_enum=device_enum,
                retry_notice=retry_notice,
            )
        )
        return {
            "device_id": device_id,
            "device_enum": device_enum,
            "remote_notice": remote_notice,
            "retry_notice": retry_notice,
            "test_motor_body": test_motor_body,
        }

    @staticmethod
    def _test_direction_schema() -> probatio.Schema:
        """Build the required, no-default direction-choice field.

        A third, clearly non-answer placeholder option occupies the
        "list" (radio) rendering's highlighted first slot (see
        options_flow_calibration.py's calibration_initial_state step for
        the same pattern) since a plain "open"/"close" select would
        visibly highlight one of them before anything is picked, looking
        like a considered answer when none was given. async_step_test_motor
        rejects submitting the placeholder (or anything other than
        "open"/"close") with an explicit on-screen error instead of
        picking a direction on its own.
        """
        return probatio.Schema(
            {
                probatio.Required("test_direction"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["unselected", "open", "close"],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="test_direction",
                    )
                )
            }
        )

    async def async_step_test_motor(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask which direction to test, then send that short test move.

        Nothing is transmitted until the person submits this form - that
        submission *is* both the direction choice and the confirmation.
        The "retry_notice" placeholder is this form's other dynamic bit of
        text: empty on the first attempt, and - once a failed send or a
        "didn't move" report has set _test_motor_retry_attempted - a short
        explanation that the previous attempt was inconclusive, so a retry
        doesn't look like an unexplained repeat of the same step. There is
        no retry limit: the person keeps choosing a direction for as long
        as they keep confirming.

        The "remote_notice" placeholder is this form's third dynamic bit
        of text, and varies by self._pairing_workflow rather than by
        retry state. A fresh pairing reaches this step via
        async_step_user(), async_step_name_device(), and
        calibration_method_choice()'s own "test_motor" menu option (all
        above), which already selected the already-paired remote's own
        channel for this motor one step earlier, during the pairing
        attempt itself - so only the programming button needs pressing
        again here before this step's own test command can reach the
        motor. async_step_test_existing() reaches this same step
        instead for an *already*-paired blind's own "Test command"
        re-test, long after its original pairing - the remote may have
        addressed other blinds in the meantime, so its own channel needs
        reselecting here too, not just the programming button pressed
        again. _test_motor_placeholders() picks the matching translated
        text for either case; the alternative pairing path - a pairing
        button pressed directly on the device itself - needs neither
        sentence and is unaffected by which one shows.

        None of that explanatory paragraph is actually shown for the
        async_step_test_existing() re-test, though: strings.json's
        "description" is just "{test_motor_body}", which
        _test_motor_placeholders() leaves empty for that workflow - the
        re-test has no pairing step left to walk through, so only the
        direction question itself (a separate field, unaffected) remains
        on screen. "remote_notice"/"retry_notice" above are still
        computed and returned the same as always for that workflow too,
        just no longer folded into anything visible - existing tests
        assert on them directly as independent ingredients, not on the
        rendered paragraph.
        """
        if not self._pending_device_id or not self._pending_device_enum:
            return self.async_abort(reason="device_not_found")

        if user_input is None:
            return self.async_show_form(
                step_id="test_motor",
                data_schema=self._test_direction_schema(),
                description_placeholders=self._test_motor_placeholders(),
            )

        test_direction = user_input.get("test_direction")
        if test_direction not in ("open", "close"):
            # Neither real option was chosen - see _test_direction_schema()'s
            # own comment for why this is reachable despite the field being
            # required.
            return self.async_show_form(
                step_id="test_motor",
                data_schema=self._test_direction_schema(),
                description_placeholders=self._test_motor_placeholders(),
                errors={"base": "test_direction_required"},
            )

        test_toward_open = test_direction == "open"
        self._pending_test_direction = test_direction
        open_action = resolve_direction_command("open", self._pending_invert_direction)
        close_action = resolve_direction_command(
            "close", self._pending_invert_direction
        )
        action = open_action if test_toward_open else close_action

        api = self._get_entry().runtime_data
        if not await api.control_blind_exclusive(
            self._pending_device_enum,
            action,
            device_id=self._pending_device_id,
        ):
            # The RF command never went out, so nothing about this
            # direction was actually tested. Inconclusive either way - the
            # person simply chooses again, same direction or the other one.
            self._test_motor_retry_attempted = True
            return self.async_show_form(
                step_id="test_motor",
                data_schema=self._test_direction_schema(),
                description_placeholders=self._test_motor_placeholders(),
                errors={"base": "command_failed"},
            )
        try:
            # Wait for the stick to actually finish sending the direction
            # command (t0) before starting the hold timer: on real hardware
            # one RF transmission can take over a second (observed ~1.1-1.2s
            # end to end), well past the old fixed delay below. Sending stop
            # before that transmission completed meant the two writes could
            # land on the shared transmitter back to back, so the motor
            # often received neither cleanly and never visibly moved - see
            # TEST_COMMAND_DELAY's own comment in const.py.
            await api.wait_for_transmitter_idle(
                "finishing the short motor test move before stopping it"
            )
            await asyncio.sleep(TEST_COMMAND_DELAY)
        finally:
            stopped = await api.control_blind_exclusive(
                self._pending_device_enum,
                CMD_STOP,
                device_id=self._pending_device_id,
            )
        if not stopped:
            # The direction command went out, but the follow-up stop never
            # did - the motor may still be running. Just as inconclusive as
            # the send-failure case above.
            self._test_motor_retry_attempted = True
            return self.async_show_form(
                step_id="test_motor",
                data_schema=self._test_direction_schema(),
                description_placeholders=self._test_motor_placeholders(),
                errors={"base": "command_failed"},
            )
        return await self.async_step_did_motor_move()

    def _did_motor_move_placeholders(self) -> dict[str, str]:
        """Build the description placeholders for the did_motor_move form."""
        return {
            "device_id": self._pending_device_id
            or _translate_phrase(self.hass, "unknown"),
            "device_enum": self._pending_device_enum
            or _translate_phrase(self.hass, "unknown"),
            "test_action": _translate_phrase(
                self.hass, self._pending_test_direction or "unknown"
            ),
        }

    @staticmethod
    def _motor_moved_result_schema(*, allow_wrong_motor: bool) -> probatio.Schema:
        """Build the required, no-default motor-moved-result field.

        Shared by both did_motor_move workflows, so a defaulted
        BooleanSelector never has to stand in for a considered answer
        (same reasoning as _test_direction_schema() above).

        The two callers differ only in which outcomes are actually on
        offer, via allow_wrong_motor: a fresh "pairing" gets all three -
        see async_step_did_motor_move()'s own docstring for what each one
        means. "existing" only ever gets "yes"/"no": a wrong-motor retry
        re-pairs at a fresh address (async_step_wrong_motor_reset_notice()),
        and an already-paired blind being re-tested has no "fresh address"
        to retry at - there being nothing for that option to actually do
        is exactly why it stays pairing-only rather than becoming a third,
        non-functional choice on every re-test. Same non-answer-placeholder
        pattern as _test_direction_schema() above either way, for the same
        reason: a required "list" (radio) select still visibly highlights
        its first real option before anything is chosen, which looks
        exactly like a considered answer.
        """
        options = ["unselected", "yes", "no"]
        if allow_wrong_motor:
            options.append("wrong_motor")
        return probatio.Schema(
            {
                probatio.Required("motor_moved_result"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="motor_moved_result",
                    )
                )
            }
        )

    async def async_step_did_motor_move(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask whether the short command moved the motor.

        Reached by async_step_test_motor() from two different places: a
        fresh pairing's own quick test, chosen via calibration_method_
        choice's "test_motor" option (self._pairing_workflow == "pairing" -
        see async_step_name_device()'s own comment), and the "existing"
        setup's re-test of an already-paired blind.

        Both workflows ask the same required, no-default question here
        (_motor_moved_result_schema()). They differ only in which
        outcomes are actually on offer. A fresh
        "pairing" gets all three: the test moved the new blind as
        expected; nothing moved, probably just a lost command, worth
        retrying the *same* address first (the common, mundane case); or
        no blind reacted correctly at all, or an additional/different,
        already-paired one also moved - which keeps its own separate
        option rather than collapsing into "nothing moved" above, because
        only the person watching the physical blinds can tell these
        symptoms apart; this integration cannot (see
        async_step_wrong_motor_reset_notice()'s own docstring for why not,
        and for what that option actually does). "existing" only ever
        gets "yes"/"no" - see _motor_moved_result_schema()'s own
        docstring for why a wrong-motor retry has nothing to do there.
        """
        allow_wrong_motor = self._pairing_workflow != "existing"
        if user_input is None:
            return self.async_show_form(
                step_id="did_motor_move",
                data_schema=self._motor_moved_result_schema(
                    allow_wrong_motor=allow_wrong_motor
                ),
                description_placeholders=self._did_motor_move_placeholders(),
            )

        valid_results = (
            ("yes", "no", "wrong_motor") if allow_wrong_motor else ("yes", "no")
        )
        motor_moved_result = user_input.get("motor_moved_result")
        if motor_moved_result not in valid_results:
            # "unselected" (or anything else) was submitted - see
            # _motor_moved_result_schema()'s own comment for why this is
            # reachable despite the field being required.
            return self.async_show_form(
                step_id="did_motor_move",
                data_schema=self._motor_moved_result_schema(
                    allow_wrong_motor=allow_wrong_motor
                ),
                description_placeholders=self._did_motor_move_placeholders(),
                errors={"base": "motor_moved_result_required"},
            )

        if motor_moved_result == "yes":
            if self._pairing_workflow == "existing":
                return self.async_abort(reason="command_test_successful")
            return await self.async_step_test_success()
        if motor_moved_result == "no":
            if self._pairing_workflow == "existing":
                # Same handling as before this option existed: an already-
                # configured blind with a known cover entity has a more
                # useful next step than an open-ended retry loop.
                return await self.async_step_edit()
            # Same handling as before this option existed: no movement
            # doesn't necessarily mean the pairing failed - the blind may
            # simply already have been sitting at the end stop in the
            # direction just chosen, or the command was just lost in the
            # ether. Show a fresh async_step_test_motor() form so the
            # person explicitly chooses a direction again (the same one,
            # or the other one) before anything more is sent, at the same
            # address - for as long as they keep saying it didn't move.
            # There is no attempt limit and no fallback to manual entry
            # here: the person can always leave the wizard if the blind
            # genuinely isn't responding, but the flow itself never gives
            # up on their behalf.
            self._test_motor_retry_attempted = True
            return await self.async_step_test_motor()
        # Only "wrong_motor" left, and only reachable when allow_wrong_motor
        # was True - i.e. never for "existing" (see valid_results above):
        # either no blind reacted correctly, or a different/additional,
        # already-paired one also moved - see
        # async_step_wrong_motor_reset_notice()'s own docstring for why
        # both symptoms get the same treatment.
        return await self.async_step_wrong_motor_reset_notice()

    async def async_step_wrong_motor_reset_notice(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Confirm the other motor has been reset, then re-pair at a fresh address.

        Reached only from async_step_did_motor_move()'s "wrong_motor"
        option, itself only ever offered during a fresh pairing (never
        from the "existing" workflow's own re-test - see that step's own
        comment) - when the person reports that the test command moved no
        blind correctly, or moved an additional/different, already-paired
        one instead of (or alongside) the new one. Both symptoms point at
        the same underlying cause: nothing stops a *different*, already-
        taught motor from also reacting to a teach/test command aimed at
        some other address - a hardware/RF-firmware behavior of the motor
        itself, not something this integration can detect or prevent. The
        only reliable recovery is a fresh attempt at a different address,
        which is what this step does once confirmed.

        Nothing has been saved to Home Assistant yet at this point -
        _finish_pairing() only ever runs much later, once calibration
        finishes (whether reached via a successful motor test or the
        manual_times alternative that skips it) - so there is no subentry
        or config entry to delete here, despite how that might look from
        the outside. What this step actually abandons is purely in-
        memory: the raw RF teach command already sent for the old
        (device_id, device_enum) pair cannot be recalled (there is no
        "un-teach" in this protocol), so whatever motor just wrongly
        adopted that identity keeps it. Simply never referencing that
        pair again from here on - which api.initialize_next_device_enum()'s
        own already-issued-enum tracking makes safe, since it never hands
        out an address this flow already asked for, even one it never
        finished using - is both the safest and the only thing actually
        achievable in software.

        The notice itself exists because bumping the address alone is not
        sufficient: the *other* motor that just wrongly reacted stays
        receptive to a teach/test command on its own already-registered
        address(es) regardless of what address this flow asks for next -
        it has to be taken out of listening range of a fresh attempt by
        the person physically resetting it first. See strings.json's own
        wrong_motor_reset_notice description for the exact, user-approved
        wording.
        """
        if user_input is None:
            return self.async_show_form(
                step_id="wrong_motor_reset_notice", data_schema=probatio.Schema({})
            )

        api = self._get_entry().runtime_data
        pairing_result = await api.pair_device_and_wait()
        if pairing_result is None:
            # Same handling as _async_pair_device()'s own original pairing
            # attempt - see that method's own comment for why this needs
            # the disconnect-vs-timeout distinction at all.
            if api.pairing_interrupted_by_disconnect:
                return self.async_abort(reason="pairing_interrupted_by_disconnect")
            return self.async_abort(reason="pairing_timeout")

        device_id, device_enum = pairing_result
        assert self._pending_device_name is not None
        self._apply_paired_device_identity(
            device_id, device_enum, device_name=self._pending_device_name
        )
        # A fresh address is a fresh start, not a continuation of whatever
        # confusion the old one caused - the retry_notice this would show
        # was specifically about *that* old address (see
        # _test_motor_placeholders()'s own comment), and no longer applies
        # to this new one.
        self._test_motor_retry_attempted = False
        return await self.async_step_test_motor()

    async def async_step_test_success(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Confirm continuing to calibration after a successful motor test.

        Not a real choice between options - "Enter travel times manually"
        lives earlier, in calibration_method_choice's own menu before the
        motor test ever runs (see that step's own docstring) - by the
        time a person reaches this step, the motor has
        already been confirmed working, so there is nothing left to
        offer manual entry as an alternative *to*. Kept as an explicit,
        plain confirmation (not silently chaining straight into
        calibration) since the person has just watched their shutter
        move and should see that result acknowledged before anything
        else starts - a form rather than a menu, since a single-option
        menu would not be a real choice either.
        """
        if user_input is None:
            return self.async_show_form(
                step_id="test_success", data_schema=probatio.Schema({})
            )
        return await self.async_step_calibration_initial_state(None)

    async def async_step_manual_times(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Collect travel times and current position by hand instead of a live run.

        Unlike the calibration_initial_state/open_instruction/close_instruction
        route (options_flow_calibration.py), nothing here actually drives
        the blind through a measured leg to a confirmed end stop - the
        person is just typing in numbers they already know. So the
        initial_state answer collected here cannot mean "whichever leg
        ran second" the way it does for a live calibration; it is read
        directly as the blind's current position instead, same two-option
        required select (reusing that step's own translation_key so no
        new strings are needed) and the same explicit-error-instead-of-a-
        silent-default handling as that step, for the same reason: a
        pairing with this field just silently defaulted to "closed" would
        be exactly the kind of unverified, possibly-wrong position this
        whole CONF_INITIAL_POSITION fallback exists to avoid.

        Reachable two ways: fresh, via calibration_method_choice, before
        any live attempt has run - neither leg has a recorded time yet;
        or mid-calibration, via calibration_timeout_choice, after one leg
        already completed for real and only the *other* one timed out.
        In that second case, whichever leg CalibrationFlowHandler.
        recorded_leg_times() shows as already measured pre-fills that
        field below instead of making the person re-enter or guess a
        number this integration already measured precisely. Each field
        stays fully editable regardless - a real measured leg is still
        just a default, not forced, in case
        the person has reason to distrust that particular run. That
        default, and the time the person actually submits for either
        field, are both rounded to two decimal places, matching the
        fields' own 0.01 step below - see this function's own comment on
        the rounding itself for why.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            initial_state = user_input.get("initial_state")
            if initial_state == "open":
                pending_initial_position: int | None = 100
            elif initial_state == "closed":
                pending_initial_position = 0
            else:
                pending_initial_position = None
                errors["base"] = "initial_state_required"

            if not errors:
                # Rounded to two decimal places, matching this field's
                # own NumberSelectorConfig step of 0.01 below - keeps
                # whatever gets stored here on a value that field (and
                # the "Edit" form, which reads this same CONF_OPEN_TIME/
                # CONF_CLOSE_TIME) will always accept again later.
                self._pending_open_time = round(
                    float(user_input[CONF_OPEN_TIME_SECONDS]), 2
                )
                self._pending_close_time = round(
                    float(user_input[CONF_CLOSE_TIME_SECONDS]), 2
                )
                self._pending_initial_position = pending_initial_position
                return await self.async_step_status_discovery_choice()

        recorded_open_time, recorded_close_time = (
            self._get_calibration_handler().recorded_leg_times()
        )
        # Rounded to two decimal places, matching the NumberSelectorConfig
        # below's own step=0.01, so a real measured time always lands on
        # a value that field will accept.
        open_time_key: probatio.Marker = (
            probatio.Required(
                CONF_OPEN_TIME_SECONDS, default=round(recorded_open_time, 2)
            )
            if recorded_open_time is not None
            else probatio.Required(CONF_OPEN_TIME_SECONDS)
        )
        close_time_key: probatio.Marker = (
            probatio.Required(
                CONF_CLOSE_TIME_SECONDS, default=round(recorded_close_time, 2)
            )
            if recorded_close_time is not None
            else probatio.Required(CONF_CLOSE_TIME_SECONDS)
        )

        return self.async_show_form(
            step_id="manual_times",
            data_schema=probatio.Schema(
                {
                    open_time_key: selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.1,
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    close_time_key: selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=0.1,
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Required("initial_state"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=["unselected", "open", "closed"],
                            mode=selector.SelectSelectorMode.LIST,
                            translation_key="initial_state",
                        )
                    ),
                }
            ),
            errors=errors,
        )

    def _apply_paired_device_identity(
        self, device_id: str, device_enum: str, *, device_name: str
    ) -> None:
        """Record (device_id, device_enum) as this blind's pending raw-teach identity.

        Factored out of what async_step_name_device() used to do inline,
        so a later retry of the same raw pairing handshake at a freshly
        bumped identity (async_step_wrong_motor_reset_notice(), reached
        when the wrong motor reacted during test_motor/did_motor_move -
        see that step's own docstring) can apply its own new identity the
        exact same way, instead of drifting out of step with it. Two
        separate pieces of state both describe this identity and both
        need to agree: self._pending_device_id/_pending_device_enum
        themselves (which _pending_data() reads directly, at call time,
        to build the eventual subentry's own data dict), and
        CalibrationFlowHandler's own parallel copy (set_selected_device()/
        enable_subentry_creation(), options_flow_calibration.py) that live
        calibration's own status-identity capture and discovery read
        instead. They only ever diverge by being updated separately, one
        at a time, by hand - which is exactly what this method rules out.

        Deliberately out of scope: every *other* pending_* field (the
        status identity a live calibration drive discovers, the open/
        close travel times, invert_direction, ...) - none of those
        describe the raw RF teach identity itself, and at every point
        this method is ever called from (name_device's own first call, or
        a wrong-motor retry - both strictly before calibration can ever
        start, see async_step_test_motor()/async_step_did_motor_move())
        the status-identity fields are still exactly the blank/unknown
        values _async_pair_device() itself set them to, with nothing in
        between able to have touched them - so there is nothing of theirs
        to refresh yet either way.
        """
        self._pending_device_id = device_id
        self._pending_device_enum = device_enum
        handler = self._get_calibration_handler()
        handler.set_selected_device(
            {
                # Pairing identity is used transiently to preserve the existing
                # calibration listener; it is not persisted as primary status.
                "id": device_id,
                "entity_id": device_id,
                "name": device_name,
                "enum": device_enum,
                # Full raw-teach identity for _notify_calibration_completed()
                # to hand off to cover.py's _handle_calibration_completed() -
                # device_id alone would collide with another channel of the
                # same multi-channel remote already registered as its own,
                # separate cover. Found in review.
                "command_device_id": str(device_id).strip().upper(),
                "command_enum": str(device_enum).strip().upper().zfill(2),
                # This is a brand-new pairing, so there is no subentry of its
                # own yet to exclude - every *other* blind already on this
                # hub is a candidate to exclude from the capture-wide
                # fallback below (see _foreign_capture_device_ids()'s own
                # docstring).
                "foreign_capture_device_ids": _foreign_capture_device_ids(
                    self._get_entry()
                ),
                # Bare device_ids of every other already-paired blind, so
                # calibration never picks an already-known remote's not-
                # yet-used channel as this motor's primary status identity
                # (see _foreign_capture_known_device_ids()'s own
                # docstring).
                "known_elsewhere_device_ids": _foreign_capture_known_device_ids(
                    self._get_entry()
                ),
            }
        )
        handler.enable_subentry_creation(
            blind_id=self._pending_blind_id,
            device_id=device_id,
            device_enum=device_enum,
            device_name=device_name,
            status_device_id=self._pending_status_device_id,
            status_enum=self._pending_status_enum,
            secondary_status_identities=(self._pending_secondary_status_identities),
            status_identity_source=self._pending_status_identity_source,
            invert_direction=self._pending_invert_direction,
        )

    async def async_step_name_device(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask user to provide a friendly name for the paired device."""
        device_id = self._pending_device_id
        device_enum = self._pending_device_enum

        if user_input is None:
            # Initial call - show form
            if not device_id:
                return self.async_abort(reason="pairing_failed")

            return self.async_show_form(
                step_id="name_device",
                data_schema=probatio.Schema(
                    {
                        probatio.Optional(CONF_DEVICE_NAME): selector.TextSelector(),
                    }
                ),
                description_placeholders={
                    "device_id": device_id,
                },
            )

        # User provided a name; configure calibration state for either workflow.
        if not device_id or not device_enum:
            return self.async_abort(reason="pairing_failed")

        device_name = user_input.get(CONF_DEVICE_NAME) or _runtime_translation_text(
            self.hass, "device_fallback_name", device_id=device_id
        )
        self._pending_device_name = device_name
        self._apply_paired_device_identity(
            device_id, device_enum, device_name=device_name
        )
        return await self.async_step_calibration_method_choice()

    async def async_step_calibration_method_choice(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose whether to calibrate live or enter travel times manually.

        Every fresh pairing reaches the same choice: calibrate live -
        which, via the "test_motor" option below, also runs a motor-test
        confirmation before calibrating - or enter travel times directly,
        with nothing sent to the motor at all. Offering this choice
        *before* committing to a live calibration matters because that
        live calibration can still time out (CALIBRATION_TIMEOUT, see its
        own comment in const.py) if the person doesn't operate the
        shutter in time, and this upfront alternative is the first of the
        two escapes calibration_timeout_choice's own menu
        (options_flow_calibration.py) offers if it does.

        This needs its own step_id-matching method - unlike a plain
        delegation target that only ever shows a form - because Home
        Assistant's flow manager validates every result's step_id
        against an async_step_<id> method on the handler, even for a
        menu result; async_step_reconfigure()/async_step_developer_
        tools() just below rely on the same self-referential pattern.
        Delegated into from async_step_name_device() once a device has
        just been named, and shown again unchanged if the flow is ever
        resumed on this step.
        """
        return self.async_show_menu(
            step_id="calibration_method_choice",
            menu_options=["test_motor", "manual_times"],
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose whether to edit settings or recalibrate a blind."""
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["edit", "test_existing", "developer_tools", "calibrate"],
        )

    def _developer_details(self) -> dict[str, Any]:
        """Return normalized protocol details for the selected blind."""
        subentry = self._get_reconfigure_subentry()
        data = subentry.data
        resolved = resolve_blind_identities(data)
        command_device_id = resolved["command_device_id"]
        command_enum = resolved["command_enum"]
        configured_source = resolved["status_identity_source"]
        primary_identity = resolved["primary_identity"]
        secondary_status_identities = resolved["secondary_status_identities"]
        status_identities = resolved["status_identities"]
        primary_status_device_id = (
            primary_identity[0]
            if primary_identity is not None
            else _runtime_translation_text(self.hass, "unknown_label")
        )
        primary_status_enum = (
            primary_identity[1] if primary_identity is not None else "--"
        )
        source_label = {
            STATUS_IDENTITY_SOURCE_MANUAL: _runtime_translation_text(
                self.hass, "manually_entered"
            ),
            STATUS_IDENTITY_SOURCE_CALIBRATION: _runtime_translation_text(
                self.hass, "source_calibration"
            ),
            STATUS_IDENTITY_SOURCE_REMOTE_DISCOVERY: _runtime_translation_text(
                self.hass, "source_remote_discovery"
            ),
            STATUS_IDENTITY_SOURCE_UNKNOWN: _runtime_translation_text(
                self.hass, "source_unknown"
            ),
        }.get(configured_source, _runtime_translation_text(self.hass, "source_legacy"))
        last_calibration_value = data.get(CONF_LAST_CALIBRATION)
        last_calibration = (
            last_calibration_value if isinstance(last_calibration_value, dict) else {}
        )
        calibration_frames = last_calibration.get("frames", [])
        calibration_groups = last_calibration.get("groups", [])
        unknown_label = _runtime_translation_text(self.hass, "unknown_label")
        calibration_frames_text = "\n".join(
            f"{frame.get('time', '--')} "
            f"{frame.get('device_id', unknown_label)}/{frame.get('enum', '--')} "
            f"cmd={frame.get('command', '--')} "
            f"phase={_translate_phrase(self.hass, frame.get('phase', 'unknown'))}"
            for frame in calibration_frames
            if isinstance(frame, dict)
        ) or _runtime_translation_text(self.hass, "none_recorded")
        calibration_candidates_text = "\n".join(
            f"{group.get('device_id', unknown_label)}/{group.get('enum', '--')}: "
            f"{','.join(group.get('commands', []))}"
            for group in calibration_groups
            if isinstance(group, dict)
        ) or _runtime_translation_text(self.hass, "none_word")
        return {
            "name": subentry.title,
            "command_device_id": command_device_id,
            "command_enum": command_enum,
            # Backward-compatible names used in existing command logs/tests.
            "status_device_id": primary_status_device_id,
            "status_enum": primary_status_enum,
            "primary_status_device_id": primary_status_device_id,
            "primary_status_enum": primary_status_enum,
            "status_identity_source": source_label,
            "secondary_status_identities": secondary_status_identities,
            "secondary_status_identities_text": (
                format_status_identities(secondary_status_identities)
                or _runtime_translation_text(self.hass, "none_word")
            ),
            "status_identities": status_identities,
            "invert_direction": bool(data.get(CONF_INVERT_DIRECTION, False)),
            "open_time": float(data.get(CONF_OPEN_TIME, DEFAULT_TRAVEL_TIME_SECONDS)),
            "close_time": float(data.get(CONF_CLOSE_TIME, DEFAULT_TRAVEL_TIME_SECONDS)),
            "last_calibration_time": (
                str(last_calibration["completed_at"])
                if last_calibration.get("completed_at")
                else _runtime_translation_text(self.hass, "never")
            ),
            "calibration_end_reason": (
                _translate_phrase(self.hass, str(last_calibration["end_reason"]))
                if last_calibration.get("end_reason")
                else _runtime_translation_text(self.hass, "not_recorded")
            ),
            "calibration_frames_text": calibration_frames_text,
            "calibration_candidates_text": calibration_candidates_text,
        }

    def _developer_snapshot(
        self,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
        dict[str, Any],
    ]:
        """Return separated frame and position diagnostics for one blind."""
        details = self._developer_details()
        api = self._get_entry().runtime_data
        empty_frame = {
            "device_id": _runtime_translation_text(self.hass, "frame_none_received"),
            "enum": "--",
            "command": "--",
            "time": "--",
            "identity_role": "none",
            "interpreted_command": "unknown",
            "position_tracking": False,
        }
        last_matched = api.get_last_received_for_identities(
            details["status_identities"]
        ) or dict(empty_frame)
        last_primary = api.get_last_primary_tracking_frame(
            details["primary_status_device_id"],
            details["primary_status_enum"],
        ) or dict(empty_frame)
        last_secondary = api.get_last_secondary_frame(
            details["secondary_status_identities"]
        ) or dict(empty_frame)
        last_position = api.get_last_position_update(
            details["command_device_id"], details["command_enum"]
        ) or {
            "source": _runtime_translation_text(self.hass, "position_none_recorded"),
            "direction": "--",
            "position_source": "unknown",
            "confirmed_since_restart": False,
            "previous_position": None,
            "new_position": None,
            "status": "--",
            "time": "--",
        }
        last_manual_sync = api.get_last_manual_position_sync(
            details["command_device_id"], details["command_enum"]
        )
        if not isinstance(last_manual_sync, dict):
            last_manual_sync = {
                "new_position": None,
                "time": _runtime_translation_text(self.hass, "never"),
            }
        return (
            details,
            last_matched,
            last_primary,
            last_secondary,
            last_position,
            last_manual_sync,
        )

    async def async_step_developer_tools(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Show live protocol diagnostics and direct test actions."""
        (
            details,
            last_received,
            last_primary,
            last_secondary,
            last_position,
            last_manual_sync,
        ) = self._developer_snapshot()
        api = self._get_entry().runtime_data
        hass = self.hass
        return self.async_show_menu(
            step_id="developer_tools",
            menu_options=DEVELOPER_TOOLS_MENU_OPTIONS,
            description_placeholders={
                "selected_blind": str(details["name"]),
                "last_device_id": last_received["device_id"],
                "last_enum": last_received["enum"],
                "last_command": last_received["command"],
                "last_time": last_received["time"],
                "command_device_id": details["command_device_id"],
                "command_enum": details["command_enum"],
                "primary_status_device_id": details["primary_status_device_id"],
                "primary_status_enum": details["primary_status_enum"],
                "status_identity_source": details["status_identity_source"],
                "last_calibration_time": details["last_calibration_time"],
                "calibration_end_reason": details["calibration_end_reason"],
                "calibration_frames": details["calibration_frames_text"],
                "calibration_candidates": details["calibration_candidates_text"],
                "secondary_status_identities": details[
                    "secondary_status_identities_text"
                ],
                "last_identity_role": _translate_phrase(
                    hass, last_received["identity_role"]
                ),
                "last_interpretation": _translate_phrase(
                    hass, last_received["interpreted_command"]
                ),
                "last_position_tracking": _yes_no(
                    hass, last_received["position_tracking"]
                ),
                "primary_last_device_id": last_primary["device_id"],
                "primary_last_enum": last_primary["enum"],
                "primary_last_command": last_primary["command"],
                "primary_last_interpretation": _translate_phrase(
                    hass, last_primary["interpreted_command"]
                ),
                "primary_last_time": last_primary["time"],
                "secondary_last_device_id": last_secondary["device_id"],
                "secondary_last_enum": last_secondary["enum"],
                "secondary_last_command": last_secondary["command"],
                "secondary_last_interpretation": _translate_phrase(
                    hass, last_secondary["interpreted_command"]
                ),
                "secondary_last_time": last_secondary["time"],
                "position_source": _translate_phrase(
                    hass,
                    last_position.get("position_source", last_position["source"]),
                ),
                "position_direction": _translate_phrase(
                    hass, last_position["direction"]
                ),
                "position_previous": (
                    "--"
                    if last_position["previous_position"] is None
                    else f"{last_position['previous_position']}%"
                ),
                "position_new": (
                    "--"
                    if last_position["new_position"] is None
                    else f"{last_position['new_position']}%"
                ),
                "position_status": _translate_phrase(hass, last_position["status"]),
                "position_time": last_position["time"],
                "current_position": (
                    "--"
                    if last_position["new_position"] is None
                    else f"{last_position['new_position']}%"
                ),
                "last_manual_sync_time": last_manual_sync["time"],
                "position_confidence": (
                    _translate_phrase(hass, last_position["status"])
                    if last_position["new_position"] is not None
                    else _translate_phrase(hass, "unknown")
                ),
                "position_confirmed_since_restart": _yes_no(
                    hass, bool(last_position.get("confirmed_since_restart"))
                ),
                "stick_connected": _yes_no(hass, api.is_connected),
                "stick_mode": _translate_phrase(hass, api.device_mode or "unknown"),
                "stick_ready": _yes_no(hass, api.transmit_ready),
                "stick_busy": _yes_no(hass, api.busy_latched),
                "result": self._developer_notice
                or _runtime_translation_text(hass, "no_test_command"),
            },
        )

    async def _async_developer_command(self, command: str) -> SubentryFlowResult:
        """Send one logical command from the developer tools menu."""
        api = self._get_entry().runtime_data
        details = self._developer_details()
        _LOGGER.warning(
            "Developer Tools command clicked selected_blind=%s "
            "command_requested=%s command_device_id=%s command_enum=%s "
            "status_device_id=%s status_enum=%s secondary_statuses=%s "
            "stick_connected=%s stick_mode=%s stick_ready=%s pairing=%s "
            "transmitter_active=%s "
            "busy_latched=%s",
            details["name"],
            command,
            details["command_device_id"],
            details["command_enum"],
            details["status_device_id"],
            details["status_enum"],
            details["secondary_status_identities_text"],
            api.is_connected,
            api.device_mode or "unknown",
            api.transmit_ready,
            api.pairing_active,
            api.transmitter_active,
            api.busy_latched,
        )

        if reason := api.transmit_block_reason:
            _LOGGER.error(
                "Developer Tools command blocked selected_blind=%s "
                "command_requested=%s reason=%s",
                details["name"],
                command,
                reason,
            )
            self._developer_notice = _runtime_translation_text(
                self.hass,
                "notice_command_blocked",
                command=_translate_phrase(self.hass, command).capitalize(),
                reason=_translate_block_reason(self.hass, reason),
            )
            return await self.async_step_developer_tools()

        invert_direction = details["invert_direction"]
        action = {
            "open": resolve_direction_command("open", invert_direction),
            "close": resolve_direction_command("close", invert_direction),
            "stop": CMD_STOP,
        }[command]
        _LOGGER.warning(
            "Developer Tools command dispatching selected_blind=%s "
            "command_requested=%s protocol_action=%s command_device_id=%s "
            "command_enum=%s",
            details["name"],
            command,
            action,
            details["command_device_id"],
            details["command_enum"],
        )
        try:
            sent = await api.control_blind_exclusive(
                details["command_enum"],
                action,
                device_id=details["command_device_id"],
                source="developer_tools",
            )
        except Exception:
            _LOGGER.exception(
                "Developer Tools command raised an exception selected_blind=%s "
                "command_requested=%s",
                details["name"],
                command,
            )
            sent = False

        if sent:
            _LOGGER.warning(
                "Developer Tools command result selected_blind=%s "
                "command_requested=%s result=written_awaiting_ack",
                details["name"],
                command,
            )
            self._developer_notice = _runtime_translation_text(
                self.hass,
                "notice_command_sent",
                command=_translate_phrase(self.hass, command).capitalize(),
            )
        else:
            _LOGGER.error(
                "Developer Tools command result selected_blind=%s "
                "command_requested=%s result=failed",
                details["name"],
                command,
            )
            self._developer_notice = _runtime_translation_text(
                self.hass,
                "notice_command_failed",
                command=_translate_phrase(self.hass, command).capitalize(),
            )
        return await self.async_step_developer_tools()

    async def async_step_test_open(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Send a direct logical-open test command."""
        return await self._async_developer_command("open")

    async def async_step_test_close(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Send a direct logical-close test command."""
        return await self._async_developer_command("close")

    async def async_step_test_stop(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Send a direct stop test command."""
        return await self._async_developer_command("stop")

    async def _async_manual_position_sync(self, position: int) -> SubentryFlowResult:
        """Apply one Developer Tools position correction to the live cover."""
        api = self._get_entry().runtime_data
        details = self._developer_details()
        _LOGGER.warning(
            "Developer Tools manual position sync clicked selected_blind=%s "
            "command_device_id=%s command_enum=%s position=%d",
            details["name"],
            details["command_device_id"],
            details["command_enum"],
            position,
        )
        try:
            synced = api.manual_sync_position(
                details["command_device_id"], details["command_enum"], position
            )
        except (TypeError, ValueError):
            _LOGGER.exception(
                "Developer Tools manual position sync rejected "
                "selected_blind=%s position=%s",
                details["name"],
                position,
            )
            synced = False

        if synced:
            self._developer_notice = _runtime_translation_text(
                self.hass, "notice_position_confirmed", position=position
            )
            # Deliberately NOT written to CONF_INITIAL_POSITION (or any
            # other durable subentry field) any more as of v1.6.0 (see
            # CHANGELOG.md): an unverified manual correction used to
            # durably override the blind's own startup fallback, so a
            # wrong click here survived every future restart. cover.py's
            # _handle_manual_position_sync()
            # (reached via the dispatcher signal api.manual_sync_position()
            # above fires) already calls async_write_ha_state(), which is
            # enough for this to survive an ordinary restart through Home
            # Assistant's own restore_state, the same as any other state
            # change - it simply no longer also gets a second, independent
            # durability guarantee on top of that.
        else:
            self._developer_notice = _runtime_translation_text(
                self.hass, "notice_position_sync_unregistered"
            )
        return await self.async_step_developer_tools()

    async def async_step_set_position_open(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Manually confirm that the blind is fully open."""
        return await self._async_manual_position_sync(100)

    async def async_step_set_position_closed(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Manually confirm that the blind is fully closed."""
        return await self._async_manual_position_sync(0)

    async def async_step_set_position_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Accept and apply an exact manual blind position."""
        if user_input is not None:
            return await self._async_manual_position_sync(int(user_input["position"]))

        *_, last_position, _last_manual_sync = self._developer_snapshot()
        default_position = last_position["new_position"]
        if not isinstance(default_position, int):
            default_position = 50
        return self.async_show_form(
            step_id="set_position_manual",
            data_schema=probatio.Schema(
                {
                    probatio.Required("position", default=default_position): (
                        selector.NumberSelector(
                            selector.NumberSelectorConfig(
                                min=0,
                                max=100,
                                step=1,
                                mode=selector.NumberSelectorMode.BOX,
                            )
                        )
                    )
                }
            ),
            description_placeholders={
                "selected_blind": str(self._developer_details()["name"]),
                "current_position": f"{default_position}%",
            },
        )

    def _prepare_existing_status_discovery(self) -> None:
        """Load the selected persisted blind as a discovery update target."""
        subentry = self._get_reconfigure_subentry()
        data = subentry.data
        self._pending_device_name = subentry.title
        self._pending_device_id = str(
            data.get(CONF_COMMAND_DEVICE_ID) or data.get(CONF_DEVICE_ID, "")
        ).upper()
        self._pending_device_enum = (
            str(data.get(CONF_COMMAND_ENUM) or data.get(CONF_DEVICE_ENUM, ""))
            .upper()
            .zfill(2)
        )
        self._status_discovery_updates_existing = True

    def _apply_remote_status_discovery(self, result: dict[str, Any]) -> None:
        """Apply one guided capture result without aliasing transmit identity."""
        self._status_discovery_result = result
        primary = result.get("primary")
        if primary is None:
            self._pending_status_device_id = None
            self._pending_status_enum = None
            self._pending_status_identity_source = STATUS_IDENTITY_SOURCE_UNKNOWN
        else:
            self._pending_status_device_id = str(primary["device_id"])
            self._pending_status_enum = str(primary["enum"])
            self._pending_status_identity_source = (
                STATUS_IDENTITY_SOURCE_REMOTE_DISCOVERY
            )
        self._pending_secondary_status_identities = [
            {"device_id": str(group["device_id"]), "enum": str(group["enum"])}
            for group in result.get("secondary", [])
        ]

    def _status_discovery_placeholders(self) -> dict[str, str]:
        """Format a complete confirmation summary without requiring log access."""
        result = self._status_discovery_result or {}
        primary = result.get("primary")
        secondary = result.get("secondary", [])
        unknown = result.get("unknown_commands", [])
        unknown_label = _runtime_translation_text(self.hass, "unknown_label")
        none_word = _runtime_translation_text(self.hass, "none_word")
        return {
            "command_identity": (
                f"{self._pending_device_id or unknown_label}/"
                f"{self._pending_device_enum or '--'}"
            ),
            "primary_identity": (
                f"{primary['device_id']}/{primary['enum']}"
                if primary is not None
                else _runtime_translation_text(self.hass, "not_discovered")
            ),
            "primary_commands": (
                ", ".join(primary.get("commands", []))
                if primary is not None
                else none_word
            ),
            "primary_timestamps": (
                ", ".join(primary.get("timestamps", []))
                if primary is not None
                else none_word
            ),
            "secondary_identities": (
                "\n".join(
                    f"{group['device_id']}/{group['enum']}: "
                    f"{','.join(group.get('commands', []))}"
                    for group in secondary
                )
                or none_word
            ),
            "unknown_commands": (
                "\n".join(
                    f"{group['device_id']}/{group['enum']}: "
                    f"{','.join(group.get('commands', []))}"
                    for group in unknown
                )
                or none_word
            ),
            "position_tracking": (
                _runtime_translation_text(self.hass, "position_tracking_available")
                if primary is not None
                else _runtime_translation_text(
                    self.hass, "position_tracking_unavailable"
                )
            ),
            "frame_count": str(len(result.get("frames", []))),
        }

    async def async_step_status_discovery_choice(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose whether to run guided remote-identity discovery, or skip it.

        A person without their original remote to hand, who doesn't need
        secondary-identity capture, or who simply wants pairing to
        finish faster, must be able to skip the guided-remote-press step
        entirely - without first landing on async_step_discover_status()'s
        own "Start listening" screen and only then having to abandon the
        *whole* pairing flow via the top-level cancel to get out of it.

        Reachable from both fresh-pairing routes - async_step_manual_
        times() above, and CalibrationFlowHandler.async_step_calibration_
        complete() (options_flow_calibration.py) for live calibration -
        the single, now-unified pairing path under "Add device" (Issue
        #78's own unification, see async_step_user()'s docstring). Not
        inserted in front of async_step_discover_status() itself, so the
        dedicated, already-configured-blind "Discover status" Developer
        Tools entry point (DEVELOPER_TOOLS_MENU_OPTIONS above) keeps
        going straight there unchanged - that one's whole purpose is
        deliberately (re)running discovery, so offering to skip it there
        would make no sense.

        Needs its own step_id-matching method for the same reason
        async_step_calibration_method_choice()'s own docstring gives:
        Home Assistant's flow manager validates every result's step_id
        against an async_step_<id> method, even for a menu result.
        """
        return self.async_show_menu(
            step_id="status_discovery_choice",
            menu_options=["discover_status", "skip_status_discovery"],
        )

    async def async_step_skip_status_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Finish pairing with no status identity, same as a "nothing found" discovery.

        Deliberately does not call async_discover_status_identities() or
        touch any of the _pending_status_*/_pending_secondary_status_
        identities attributes at all - they are already at their
        freshly-reset defaults for this pairing attempt (_async_pair_
        device()'s own reset block; STATUS_IDENTITY_SOURCE_UNKNOWN, None,
        and an empty list respectively), which is exactly the same state
        a real discovery attempt that found nothing usable would leave
        behind. Delegating straight into async_step_confirm_status_
        discovery()'s own already-tested "finish" branches (both the
        live-calibration _pending_finish_data one and the manual-entry
        _pending_data() one already handle an unknown/empty status
        identity correctly, since that is also what a declined/not-yet-
        run Developer Tools discovery leaves them at) avoids duplicating
        that finishing logic a second time here.
        """
        return await self.async_step_confirm_status_discovery(user_input={})

    async def async_step_discover_status(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Guide an original-remote sequence and capture all received identities.

        Passes known_elsewhere_device_ids the same way calibration already
        does (_foreign_capture_known_device_ids()), so a shared remote
        pressed during this listening window is preferred as secondary,
        not primary, whenever this blind's own, genuinely new motor also
        answered - see finish_status_frame_capture()'s own docstring
        (api.py) for why this plain capture needs that preference too.
        """
        if not self._pending_device_id:
            self._prepare_existing_status_discovery()
        unknown_label = _runtime_translation_text(self.hass, "unknown_label")
        placeholders = {
            "selected_blind": self._pending_device_name
            or _runtime_translation_text(self.hass, "device_generic"),
            "command_identity": (
                f"{self._pending_device_id or unknown_label}/"
                f"{self._pending_device_enum or '--'}"
            ),
        }
        if user_input is None:
            return self.async_show_form(
                step_id="discover_status",
                data_schema=probatio.Schema({}),
                description_placeholders=placeholders,
            )

        api = self._get_entry().runtime_data
        # Only an already-reconfirmed *existing* blind (Developer Tools/
        # reconfigure entry point, self._status_discovery_updates_existing)
        # has a subentry of its own to exclude - a brand-new pairing has
        # none yet, matching _async_pair_device()'s own
        # _foreign_capture_known_device_ids() call above.
        known_elsewhere_device_ids = _foreign_capture_known_device_ids(
            self._get_entry(),
            exclude_subentry_id=(
                self._get_reconfigure_subentry().subentry_id
                if self._status_discovery_updates_existing
                else None
            ),
        )
        try:
            result = await api.async_discover_status_identities(
                known_elsewhere_device_ids=known_elsewhere_device_ids
            )
        except ConnectionError:
            return self.async_show_form(
                step_id="discover_status",
                data_schema=probatio.Schema({}),
                errors={"base": "status_discovery_unavailable"},
                description_placeholders=placeholders,
            )
        except RuntimeError:
            return self.async_show_form(
                step_id="discover_status",
                data_schema=probatio.Schema({}),
                errors={"base": "status_discovery_busy"},
                description_placeholders=placeholders,
            )
        self._apply_remote_status_discovery(result)
        return await self.async_step_confirm_status_discovery()

    async def async_step_confirm_status_discovery(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Confirm detected primary/secondary identities before persistence."""
        if user_input is None:
            return self.async_show_form(
                step_id="confirm_status_discovery",
                data_schema=probatio.Schema({}),
                description_placeholders=self._status_discovery_placeholders(),
            )

        if self._status_discovery_updates_existing:
            entry = self._get_entry()
            subentry = self._get_reconfigure_subentry()
            data = dict(subentry.data)
            existing_status_identity = normalize_status_identity(
                data.get(CONF_STATUS_DEVICE_ID), data.get(CONF_STATUS_ENUM)
            )
            existing_status_confirmed = (
                existing_status_identity is not None
                and data.get(CONF_STATUS_IDENTITY_SOURCE)
                != STATUS_IDENTITY_SOURCE_UNKNOWN
            )
            discovered_identity = (
                normalize_status_identity(
                    self._pending_status_device_id, self._pending_status_enum
                )
                if self._pending_status_device_id is not None
                and self._pending_status_enum is not None
                else None
            )
            if (
                discovered_identity is not None
                and existing_status_confirmed
                and discovered_identity != existing_status_identity
            ):
                # Discovery found a *different* device than the one
                # already confirmed for this blind - for example, this
                # blind's own electric strap winder already has a
                # working status identity from an earlier calibration,
                # and this detour was run with the original remote
                # instead, which this same stick also hears. Mirrors the
                # identical protection the fresh-pairing branch below
                # already has: keep the existing primary exactly as it
                # is, and fold this run's own primary (plus whatever it
                # separately saw as secondary) into the secondary list
                # instead of replacing anything.
                merged_secondary = list(
                    normalize_status_identities(
                        data.get(CONF_SECONDARY_STATUS_IDENTITIES)
                    )
                )
                additional_identities = list(
                    normalize_status_identities(
                        self._pending_secondary_status_identities
                    )
                )
                additional_identities.append(discovered_identity)
                for identity in additional_identities:
                    if (
                        identity != existing_status_identity
                        and identity not in merged_secondary
                    ):
                        merged_secondary.append(identity)
                data[CONF_SECONDARY_STATUS_IDENTITIES] = serialize_status_identities(
                    merged_secondary
                )
            elif discovered_identity is not None:
                # Discovery found something, and either it matches the
                # device already confirmed or there was nothing confirmed
                # yet worth protecting - this flow's whole purpose on an
                # already-configured blind is to let the person
                # deliberately (re)set its status identity via the
                # remote, so a clean result applies.
                data[CONF_STATUS_IDENTITY_SOURCE] = self._pending_status_identity_source
                data[CONF_SECONDARY_STATUS_IDENTITIES] = list(
                    self._pending_secondary_status_identities
                )
                data[CONF_STATUS_DEVICE_ID] = self._pending_status_device_id
                data[CONF_STATUS_ENUM] = self._pending_status_enum
            elif existing_status_confirmed:
                # Discovery found nothing usable - wrong button, pressed
                # too fast, RF interference - which is an inconclusive
                # attempt, not a deliberate "clear this" action. Mirrors
                # the kind of protection recalibration's own
                # async_step_calibration_complete()
                # (options_flow_calibration.py) already has for its own,
                # analogous "discovered nothing" case. Leave data
                # untouched: keeps the existing identity exactly as it was.
                _LOGGER.info(
                    "Status discovery for %s found nothing usable; "
                    "keeping the existing status identity instead of "
                    "erasing it",
                    self._pending_device_name or "unknown device",
                )
            else:
                # Nothing existing worth protecting - safe to record this
                # as unknown, same as always.
                data[CONF_STATUS_IDENTITY_SOURCE] = self._pending_status_identity_source
                data[CONF_SECONDARY_STATUS_IDENTITIES] = list(
                    self._pending_secondary_status_identities
                )
                data.pop(CONF_STATUS_DEVICE_ID, None)
                data.pop(CONF_STATUS_ENUM, None)
            return self.async_update_and_abort(entry, subentry, data=data)

        if self._pending_finish_data is not None:
            if not self._pending_device_name:
                return self.async_abort(reason="device_not_found")
            data = self._pending_finish_data
            self._pending_finish_data = None
            # `data` already carries whatever the live calibration drive
            # itself found (CalibrationFlowHandler.
            # async_step_calibration_complete(), options_flow_calibration.py
            # - a *different* instance from this flow; see
            # `_pending_finish_data`'s own docstring in __init__). The
            # self._pending_status_*/_pending_secondary_status_identities
            # fields below are *this* flow's own copies, updated only by
            # async_step_discover_status() via _apply_remote_status_
            # discovery() - so they're only trustworthy once a guided
            # discovery attempt actually ran and found a primary identity
            # this round. Skipping discovery (the common case, see
            # async_step_skip_status_discovery()) or an inconclusive
            # attempt must not discard the calibration drive's own, often
            # more complete, findings. Mirrors the "don't erase a
            # known-good identity with an inconclusive new one"
            # protection the branch above applies, and that recalibration's
            # own async_step_calibration_complete() has always had. The
            # check just below protects the same already-confirmed
            # identity a second way: from a *conclusive* but differing
            # discovery result, not just an empty/skipped one.
            discovery_primary = (
                self._status_discovery_result.get("primary")
                if self._status_discovery_result is not None
                else None
            )
            # Whatever the calibration drive itself already confirmed as
            # this blind's own primary is self-echo evidence (it heard its
            # *own* just-sent command - see summarize_status_discovery_
            # frames()'s own phase_confirmed_frame_count scoring,
            # identities.py), at least as trustworthy as this detour's own
            # press-order guess - so it must not simply be discarded just
            # because this detour recognizes a *different* device as the
            # one actually pressed. That difference is expected, not an
            # error: an electric strap winder's motor echoes its own
            # commanded moves under one identity while the original
            # remote driving the same physical blind is heard under a
            # different one entirely - both real, neither one wrong.
            existing_status_identity = normalize_status_identity(
                data.get(CONF_STATUS_DEVICE_ID), data.get(CONF_STATUS_ENUM)
            )
            existing_status_confirmed = (
                existing_status_identity is not None
                and data.get(CONF_STATUS_IDENTITY_SOURCE)
                != STATUS_IDENTITY_SOURCE_UNKNOWN
            )
            discovered_identity = (
                normalize_status_identity(
                    self._pending_status_device_id, self._pending_status_enum
                )
                if discovery_primary is not None
                else None
            )
            if (
                discovered_identity is not None
                and existing_status_confirmed
                and discovered_identity != existing_status_identity
            ):
                # Keep the calibration-confirmed primary exactly as it is,
                # and fold this detour's own primary (plus whatever it
                # separately saw as secondary) into the secondary list
                # instead of using either to replace anything.
                merged_secondary = list(
                    normalize_status_identities(
                        data.get(CONF_SECONDARY_STATUS_IDENTITIES)
                    )
                )
                additional_identities = list(
                    normalize_status_identities(
                        self._pending_secondary_status_identities
                    )
                )
                additional_identities.append(discovered_identity)
                for identity in additional_identities:
                    if (
                        identity != existing_status_identity
                        and identity not in merged_secondary
                    ):
                        merged_secondary.append(identity)
                data[CONF_SECONDARY_STATUS_IDENTITIES] = serialize_status_identities(
                    merged_secondary
                )
            elif discovery_primary is not None:
                data[CONF_STATUS_IDENTITY_SOURCE] = self._pending_status_identity_source
                data[CONF_SECONDARY_STATUS_IDENTITIES] = list(
                    self._pending_secondary_status_identities
                )
                data[CONF_STATUS_DEVICE_ID] = self._pending_status_device_id
                data[CONF_STATUS_ENUM] = self._pending_status_enum
            return self._finish_pairing(title=self._pending_device_name, data=data)

        if (
            not self._pending_device_name
            or self._pending_open_time is None
            or self._pending_close_time is None
        ):
            return self.async_abort(reason="device_not_found")
        return self._finish_pairing(
            title=self._pending_device_name, data=self._pending_data()
        )

    async def async_step_teach_motor(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Teach the USB transmitter to a motor, then send Open and Stop."""
        details = self._developer_details()
        if user_input is None:
            return self.async_show_form(
                step_id="teach_motor",
                data_schema=probatio.Schema({}),
                description_placeholders={
                    "selected_blind": str(details["name"]),
                    "command_device_id": details["command_device_id"],
                    "command_enum": details["command_enum"],
                },
            )

        api = self._get_entry().runtime_data
        if reason := api.transmit_block_reason:
            _LOGGER.error(
                "Motor teach blocked selected_blind=%s reason=%s",
                details["name"],
                reason,
            )
            self._developer_notice = _runtime_translation_text(
                self.hass,
                "notice_teach_blocked",
                reason=_translate_block_reason(self.hass, reason),
            )
            return await self.async_step_developer_tools()

        _LOGGER.warning(
            "Motor teach requested selected_blind=%s command_device_id=%s "
            "command_enum=%s status_device_id=%s status_enum=%s",
            details["name"],
            details["command_device_id"],
            details["command_enum"],
            details["status_device_id"],
            details["status_enum"],
        )
        try:
            taught = await api.teach_motor(
                details["command_enum"],
                device_id=details["command_device_id"],
                source="developer_tools",
            )
            opened = False
            stopped = False
            if taught:
                open_action = resolve_direction_command(
                    "open", details["invert_direction"]
                )
                opened = await api.control_blind_exclusive(
                    details["command_enum"],
                    open_action,
                    device_id=details["command_device_id"],
                    source="developer_tools",
                )
                if opened:
                    # See the matching comment in async_step_test_motor:
                    # wait for the stick's own t0 before starting the hold
                    # timer, so the follow-up stop below never lands while
                    # the open/close command is still physically going out.
                    await api.wait_for_transmitter_idle(
                        "finishing the teach-and-test move before stopping it"
                    )
                    await asyncio.sleep(TEST_COMMAND_DELAY)
                    stopped = await api.control_blind_exclusive(
                        details["command_enum"],
                        CMD_STOP,
                        device_id=details["command_device_id"],
                        source="developer_tools",
                    )
        except Exception:
            _LOGGER.exception(
                "Motor teach/test raised an exception selected_blind=%s",
                details["name"],
            )
            taught = opened = stopped = False

        if taught and opened and stopped:
            self._developer_notice = _runtime_translation_text(
                self.hass, "notice_teach_test_sent"
            )
        else:
            self._developer_notice = _runtime_translation_text(
                self.hass, "notice_teach_test_failed"
            )
        return await self.async_step_developer_tools()

    async def async_step_send_raw_command(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Validate and send an exact Schellenberg RF command payload."""
        details = self._developer_details()
        default_payload = f"ss{details['command_enum']}9{CMD_UP}0000"
        errors: dict[str, str] = {}
        if user_input is not None:
            payload = str(user_input.get("payload", "")).strip()
            _LOGGER.warning(
                "Developer Tools raw RF requested selected_blind=%s payload=%s",
                details["name"],
                payload,
            )
            try:
                sent = await self._get_entry().runtime_data.send_raw_transmit(
                    payload, source="developer_tools"
                )
            except ValueError:
                sent = False
                errors["payload"] = "invalid_raw_payload"
            if sent:
                self._developer_notice = _runtime_translation_text(
                    self.hass, "notice_raw_sent", payload=payload
                )
                return await self.async_step_developer_tools()
            if not errors:
                errors["base"] = "transmit_failed"

        return self.async_show_form(
            step_id="send_raw_command",
            data_schema=probatio.Schema(
                {
                    probatio.Required("payload", default=default_payload): (
                        selector.TextSelector()
                    )
                }
            ),
            errors=errors,
            description_placeholders={
                "selected_blind": str(details["name"]),
                "command_enum": details["command_enum"],
            },
        )

    async def async_step_reset_stick(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Reset local stick state and reopen the serial connection."""
        api = self._get_entry().runtime_data
        ready = await api.reset_and_reconnect()
        self._developer_notice = (
            _runtime_translation_text(self.hass, "notice_reset_ready")
            if ready
            else _runtime_translation_text(
                self.hass,
                "notice_reset_not_ready",
                connected=_yes_no(self.hass, api.is_connected),
                mode=_translate_phrase(self.hass, api.device_mode or "unknown"),
            )
        )
        return await self.async_step_developer_tools()

    async def async_step_copy_diagnostics(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Show a copyable text snapshot for troubleshooting."""
        if user_input is not None:
            return await self.async_step_developer_tools()

        (
            details,
            last_received,
            last_primary,
            last_secondary,
            last_position,
            last_manual_sync,
        ) = self._developer_snapshot()
        api = self._get_entry().runtime_data
        hass = self.hass

        def _t(key: str, **kwargs: Any) -> str:
            """Shorthand for _runtime_translation_text(hass, key, **kwargs).

            Saves repeating `hass` at every one of the many calls the
            diagnostics text assembled below makes into runtime_
            translation_text.py's lookup table.
            """
            return _runtime_translation_text(hass, key, **kwargs)

        def _position_text(value: int | None) -> str:
            """Render a position percentage the same way the live panel does.

            None (nothing recorded yet, e.g. a freshly set up or
            just-restarted blind) renders as "--", matching the live
            panel, rather than the raw literal word "None". Mirrors
            async_step_developer_tools()'s own position_previous/
            position_new placeholders above, and is applied to
            current_estimated_position too - the same field as
            new_position, read a second time for the confidence section.
            """
            return "--" if value is None else f"{value}%"

        diagnostics = "\n".join(
            (
                _t("diag_title"),
                _t("diag_selected_blind", value=details["name"]),
                "",
                _t("diag_section_stick_state"),
                _t("diag_connected", value=_yes_no(hass, api.is_connected)),
                _t(
                    "diag_mode",
                    value=_translate_phrase(hass, api.device_mode or "unknown"),
                ),
                _t("diag_ready", value=_yes_no(hass, api.transmit_ready)),
                _t("diag_pairing_active", value=_yes_no(hass, api.pairing_active)),
                _t(
                    "diag_transmitter_active",
                    value=_yes_no(hass, api.transmitter_active),
                ),
                _t("diag_busy_latched", value=_yes_no(hass, api.busy_latched)),
                "",
                _t("diag_section_ack_semantics"),
                _t("diag_ack_note_1"),
                _t("diag_ack_note_2"),
                "",
                _t("diag_section_last_matched_frame"),
                _t("diag_device_id", value=last_received["device_id"]),
                _t("diag_enum", value=last_received["enum"]),
                _t(
                    "diag_identity_role",
                    value=_translate_phrase(hass, last_received["identity_role"]),
                ),
                _t("diag_command", value=last_received["command"]),
                _t(
                    "diag_interpretation",
                    value=_translate_phrase(hass, last_received["interpreted_command"]),
                ),
                _t(
                    "diag_position_tracking_value",
                    value=_yes_no(hass, last_received["position_tracking"]),
                ),
                _t("diag_time", value=last_received["time"]),
                "",
                _t("diag_section_last_primary_frame"),
                _t("diag_device_id", value=last_primary["device_id"]),
                _t("diag_enum", value=last_primary["enum"]),
                _t("diag_command", value=last_primary["command"]),
                _t(
                    "diag_interpretation",
                    value=_translate_phrase(hass, last_primary["interpreted_command"]),
                ),
                _t("diag_time", value=last_primary["time"]),
                "",
                _t("diag_section_last_secondary_frame"),
                _t("diag_device_id", value=last_secondary["device_id"]),
                _t("diag_enum", value=last_secondary["enum"]),
                _t("diag_command", value=last_secondary["command"]),
                _t(
                    "diag_interpretation",
                    value=_translate_phrase(
                        hass, last_secondary["interpreted_command"]
                    ),
                ),
                _t("diag_time", value=last_secondary["time"]),
                "",
                _t("diag_section_last_position_update"),
                _t(
                    "diag_source",
                    value=_translate_phrase(
                        hass,
                        last_position.get("position_source", last_position["source"]),
                    ),
                ),
                _t(
                    "diag_details",
                    value=_translate_position_detail(hass, last_position["source"]),
                ),
                _t(
                    "diag_direction",
                    value=_translate_phrase(hass, last_position["direction"]),
                ),
                _t(
                    "diag_previous_position",
                    value=_position_text(last_position["previous_position"]),
                ),
                _t(
                    "diag_new_position",
                    value=_position_text(last_position["new_position"]),
                ),
                _t(
                    "diag_status",
                    value=_translate_phrase(hass, last_position["status"]),
                ),
                _t("diag_time", value=last_position["time"]),
                "",
                _t("diag_section_position_confidence"),
                _t(
                    "diag_current_estimated_position",
                    value=_position_text(last_position["new_position"]),
                ),
                _t("diag_last_manual_sync_time", value=last_manual_sync["time"]),
                _t(
                    "diag_confidence",
                    value=_translate_phrase(hass, last_position["status"]),
                ),
                _t(
                    "diag_confirmed_since_restart",
                    value=_yes_no(
                        hass, bool(last_position.get("confirmed_since_restart"))
                    ),
                ),
                "",
                _t("diag_section_current_transmit_target"),
                _t("diag_device_id", value=details["command_device_id"]),
                _t("diag_enum", value=details["command_enum"]),
                "",
                _t("diag_section_configured_primary_identity"),
                _t("diag_device_id", value=details["primary_status_device_id"]),
                _t("diag_enum", value=details["primary_status_enum"]),
                _t("diag_source", value=details["status_identity_source"]),
                _t("diag_section_configured_secondary_identities"),
                details["secondary_status_identities_text"],
                "",
                _t("diag_section_last_calibration_run"),
                _t("diag_completed", value=details["last_calibration_time"]),
                _t("diag_end_reason", value=details["calibration_end_reason"]),
                _t("diag_frames_observed"),
                details["calibration_frames_text"],
                _t("diag_candidate_identities"),
                details["calibration_candidates_text"],
                _t("diag_open_time", value=f"{details['open_time']:.2f}"),
                _t("diag_close_time", value=f"{details['close_time']:.2f}"),
                _t(
                    "diag_invert_direction",
                    value=_yes_no(hass, details["invert_direction"]),
                ),
            )
        )
        return self.async_show_form(
            step_id="copy_diagnostics",
            data_schema=probatio.Schema(
                {
                    probatio.Required("diagnostics", default=diagnostics): (
                        selector.TextSelector(
                            selector.TextSelectorConfig(multiline=True)
                        )
                    )
                }
            ),
        )

    async def async_step_test_existing(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Load an existing blind into the short command test."""
        subentry = self._get_reconfigure_subentry()
        data = subentry.data
        self._pending_device_name = subentry.title
        # Normalized the same way as _prepare_existing_status_discovery()
        # below, so both entry points into the short command test present
        # identities consistently regardless of the case they happen to be
        # stored in.
        self._pending_device_id = str(
            data.get(CONF_COMMAND_DEVICE_ID) or data.get(CONF_DEVICE_ID, "")
        ).upper()
        self._pending_device_enum = (
            str(data.get(CONF_COMMAND_ENUM) or data.get(CONF_DEVICE_ENUM, ""))
            .upper()
            .zfill(2)
        )
        self._pending_status_device_id = str(
            data.get(CONF_STATUS_DEVICE_ID) or self._pending_device_id
        ).upper()
        self._pending_status_enum = str(
            data.get(CONF_STATUS_ENUM) or self._pending_device_enum
        ).upper()
        self._pending_secondary_status_identities = serialize_status_identities(
            normalize_status_identities(data.get(CONF_SECONDARY_STATUS_IDENTITIES))
        )
        self._pending_open_time = float(
            data.get(CONF_OPEN_TIME, DEFAULT_TRAVEL_TIME_SECONDS)
        )
        self._pending_close_time = float(
            data.get(CONF_CLOSE_TIME, DEFAULT_TRAVEL_TIME_SECONDS)
        )
        self._pending_invert_direction = bool(data.get(CONF_INVERT_DIRECTION, False))
        self._pairing_workflow = "existing"
        return await self.async_step_test_motor(user_input)

    async def async_step_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a blind while preserving its subentry and entity unique IDs.

        The submitted open/close times and resend delays are all rounded
        to two decimal places before being stored, matching each of those
        fields' own 0.01 step - see this function's own comments on that
        rounding for why.
        """
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        current_data = dict(subentry.data)
        command_device_id = str(
            current_data.get(CONF_COMMAND_DEVICE_ID)
            or current_data.get(CONF_DEVICE_ID, "")
        )
        command_enum = str(
            current_data.get(CONF_COMMAND_ENUM)
            or current_data.get(CONF_DEVICE_ENUM, "")
        )
        current_status_source = current_data.get(CONF_STATUS_IDENTITY_SOURCE)
        if current_status_source == STATUS_IDENTITY_SOURCE_UNKNOWN:
            status_device_id = str(current_data.get(CONF_STATUS_DEVICE_ID) or "")
            status_enum = str(current_data.get(CONF_STATUS_ENUM) or "")
        else:
            status_device_id = str(
                current_data.get(CONF_STATUS_DEVICE_ID) or command_device_id
            )
            status_enum = str(current_data.get(CONF_STATUS_ENUM) or command_enum)
        secondary_status_text = format_status_identities(
            current_data.get(CONF_SECONDARY_STATUS_IDENTITIES)
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            device_name = str(user_input[CONF_DEVICE_NAME]).strip()
            command_device_id = str(user_input[CONF_DEVICE_ID]).strip().upper()
            command_enum = str(user_input[CONF_DEVICE_ENUM]).strip().upper()
            status_device_id = (
                str(user_input.get(CONF_STATUS_DEVICE_ID, "")).strip().upper()
            )
            status_enum = str(user_input.get(CONF_STATUS_ENUM, "")).strip().upper()
            secondary_status_text = str(
                user_input.get(CONF_SECONDARY_STATUS_IDENTITIES, "")
            )
            try:
                secondary_identities = parse_status_identities_text(
                    secondary_status_text
                )
            except ValueError:
                secondary_identities = ()
                errors[CONF_SECONDARY_STATUS_IDENTITIES] = "invalid_status_identities"
            primary_identity = (
                (status_device_id, status_enum)
                if status_device_id and status_enum
                else None
            )
            secondary_identities = tuple(
                identity
                for identity in secondary_identities
                if primary_identity is None or identity != primary_identity
            )
            # Rounded to two decimal places immediately on parsing, matching
            # these fields' own NumberSelectorConfig step=0.01 further down
            # - keeps whatever gets stored here on a value that field will
            # always accept again the next time this form opens.
            open_time = round(float(user_input[CONF_OPEN_TIME_SECONDS]), 2)
            close_time = round(float(user_input[CONF_CLOSE_TIME_SECONDS]), 2)
            move_resends = int(user_input[CONF_MOVE_RESENDS])
            stop_resends = int(user_input[CONF_STOP_RESENDS])
            # Same reasoning as the open/close-time fields just above, for
            # these fields' own NumberSelectorConfig step=0.01 instead.
            move_resend_delay = round(float(user_input[CONF_MOVE_RESEND_DELAY]), 2)
            stop_resend_delay = round(float(user_input[CONF_STOP_RESEND_DELAY]), 2)

            if not device_name:
                errors[CONF_DEVICE_NAME] = "required"
            if not self._is_hex_value(command_device_id, 6):
                errors[CONF_DEVICE_ID] = "invalid_device_id"
            if not self._is_hex_value(command_enum, 2):
                errors[CONF_DEVICE_ENUM] = "invalid_device_enum"
            if bool(status_device_id) != bool(status_enum):
                errors[
                    CONF_STATUS_ENUM if status_device_id else CONF_STATUS_DEVICE_ID
                ] = "status_identity_incomplete"
            if status_device_id and not self._is_hex_value(status_device_id, 6):
                errors[CONF_STATUS_DEVICE_ID] = "invalid_device_id"
            if status_enum and not self._is_hex_value(status_enum, 2):
                errors[CONF_STATUS_ENUM] = "invalid_device_enum"
            # This form's schema deliberately has no selector-level `min`
            # for either field, so a non-positive value reaches here
            # instead of being rejected earlier as a raw, untranslated
            # schema error that would abort the whole flow rather than
            # re-showing this form with a normal, translated field error.
            if open_time <= 0:
                errors[CONF_OPEN_TIME_SECONDS] = "invalid_travel_time"
            if close_time <= 0:
                errors[CONF_CLOSE_TIME_SECONDS] = "invalid_travel_time"
            # Zero is a deliberate, valid choice here (disables resends for
            # just this blind) - only a negative count is rejected, unlike
            # open_time/close_time above where zero itself is already
            # invalid.
            if move_resends < 0:
                errors[CONF_MOVE_RESENDS] = "invalid_resend_count"
            if stop_resends < 0:
                errors[CONF_STOP_RESENDS] = "invalid_resend_count"
            # Same reasoning as the resend counts above: 0 is a deliberate,
            # valid choice (fire a resend immediately, with no wait at
            # all), only a negative delay is rejected.
            if move_resend_delay < 0:
                errors[CONF_MOVE_RESEND_DELAY] = "invalid_resend_delay"
            if stop_resend_delay < 0:
                errors[CONF_STOP_RESEND_DELAY] = "invalid_resend_delay"

            # **Fixed:** this used to compare the full (device_id, enum)
            # command identity, not command_enum alone - on the theory
            # that a multi-channel remote's single sender ID legitimately
            # identifies more than one blind, so command_device_id alone
            # would falsely block saving this edit against another cover
            # that merely shares the same sender ID on a different
            # channel. That reasoning conflates the receive side with the
            # transmit side: control_blind() never puts any device_id in
            # the outgoing frame at all (see that method's own comment in
            # api.py) - this stick always transmits as its own fixed
            # hub_id, with only the enum distinguishing one blind's
            # command from another's. So a stored command_device_id that
            # merely differs (a stale legacy-capture value, or a typo
            # here) can never change what actually goes out on the wire,
            # and comparing it let two blinds end up sharing one
            # command_enum - and so one physical RF command - with no
            # warning. Only command_enum is compared now, matching
            # initialize_next_device_enum()'s own hub-wide (not
            # per-device_id) enum namespace and round 1's identical fix to
            # _existing_blind_enums()/reserve_group_enum().
            if any(
                candidate.subentry_id != subentry.subentry_id
                and str(
                    candidate.data.get(CONF_COMMAND_ENUM)
                    or candidate.data.get(CONF_DEVICE_ENUM, "")
                ).upper()
                == command_enum
                for candidate in entry.subentries.values()
            ):
                errors[CONF_DEVICE_ID] = "already_configured"

            # The command identity check above has no equivalent for the
            # primary status identity: _register_status_identity() in
            # api.py reassigns a status identity from one entity to
            # another at runtime (now raising a repair issue too, but only
            # once the reload after this config flow actually runs), so
            # two subentries could otherwise be created sharing the same
            # device_id/enum with no error shown *here*, and whichever
            # registers last steals the other's position-tracking frames
            # until that repair issue is noticed. A candidate whose own
            # status source is STATUS_IDENTITY_SOURCE_UNKNOWN is skipped:
            # it has no real, confirmed status identity to collide with
            # (see the matching STATUS_IDENTITY_SOURCE_UNKNOWN check this
            # function already does above when pre-filling this same
            # subentry's own display value) - treating its
            # defaulted-to-command fallback as a real
            # identity here would produce false-positive collisions against
            # perfectly normal setups where a *different* blind's status
            # identity legitimately equals its own command identity. Only
            # the primary identity is covered here - secondary status
            # identities are not cross-checked against other subentries.
            if status_device_id and status_enum:
                new_status_identity = (status_device_id, status_enum)
                if any(
                    candidate.subentry_id != subentry.subentry_id
                    and candidate.data.get(CONF_STATUS_IDENTITY_SOURCE)
                    != STATUS_IDENTITY_SOURCE_UNKNOWN
                    and (
                        str(
                            candidate.data.get(CONF_STATUS_DEVICE_ID)
                            or candidate.data.get(CONF_COMMAND_DEVICE_ID)
                            or candidate.data.get(CONF_DEVICE_ID, "")
                        ).upper(),
                        str(
                            candidate.data.get(CONF_STATUS_ENUM)
                            or candidate.data.get(CONF_COMMAND_ENUM)
                            or candidate.data.get(CONF_DEVICE_ENUM, "")
                        ).upper(),
                    )
                    == new_status_identity
                    for candidate in entry.subentries.values()
                ):
                    errors[CONF_STATUS_DEVICE_ID] = "already_configured"

            if not errors:
                current_data.update(
                    {
                        CONF_DEVICE_ID: command_device_id,
                        CONF_DEVICE_ENUM: command_enum,
                        CONF_COMMAND_DEVICE_ID: command_device_id,
                        CONF_COMMAND_ENUM: command_enum,
                        CONF_STATUS_IDENTITY_SOURCE: (
                            STATUS_IDENTITY_SOURCE_MANUAL
                            if status_device_id and status_enum
                            else STATUS_IDENTITY_SOURCE_UNKNOWN
                        ),
                        CONF_SECONDARY_STATUS_IDENTITIES: (
                            serialize_status_identities(secondary_identities)
                        ),
                        CONF_OPEN_TIME: open_time,
                        CONF_CLOSE_TIME: close_time,
                        CONF_MOVE_RESENDS: move_resends,
                        CONF_STOP_RESENDS: stop_resends,
                        CONF_MOVE_RESEND_DELAY: move_resend_delay,
                        CONF_STOP_RESEND_DELAY: stop_resend_delay,
                        CONF_INVERT_DIRECTION: bool(
                            user_input.get(CONF_INVERT_DIRECTION, False)
                        ),
                    }
                )
                if status_device_id and status_enum:
                    current_data[CONF_STATUS_DEVICE_ID] = status_device_id
                    current_data[CONF_STATUS_ENUM] = status_enum
                else:
                    current_data.pop(CONF_STATUS_DEVICE_ID, None)
                    current_data.pop(CONF_STATUS_ENUM, None)
                return self.async_update_and_abort(
                    entry,
                    subentry,
                    title=device_name,
                    data=current_data,
                )

        return self.async_show_form(
            step_id="edit",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_DEVICE_NAME,
                        default=subentry.title,
                    ): selector.TextSelector(),
                    probatio.Required(
                        CONF_DEVICE_ID,
                        default=command_device_id,
                    ): selector.TextSelector(),
                    probatio.Required(
                        CONF_DEVICE_ENUM,
                        default=command_enum,
                    ): selector.TextSelector(),
                    probatio.Optional(
                        CONF_STATUS_DEVICE_ID,
                        default=status_device_id,
                    ): selector.TextSelector(),
                    probatio.Optional(
                        CONF_STATUS_ENUM,
                        default=status_enum,
                    ): selector.TextSelector(),
                    probatio.Optional(
                        CONF_SECONDARY_STATUS_IDENTITIES,
                        default=secondary_status_text,
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(multiline=True)
                    ),
                    # No `min` here either - see the matching comment on
                    # this step's own `invalid_travel_time` validation
                    # above. The 0.01 step is kept in sync with the
                    # matching rounding at parse time above.
                    probatio.Required(
                        CONF_OPEN_TIME_SECONDS,
                        default=current_data.get(
                            CONF_OPEN_TIME, DEFAULT_TRAVEL_TIME_SECONDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Required(
                        CONF_CLOSE_TIME_SECONDS,
                        default=current_data.get(
                            CONF_CLOSE_TIME, DEFAULT_TRAVEL_TIME_SECONDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Optional(
                        CONF_INVERT_DIRECTION,
                        default=current_data.get(CONF_INVERT_DIRECTION, False),
                    ): selector.BooleanSelector(),
                    # No `min` here either, for the same reason as the
                    # open/close time fields above - see this step's own
                    # `invalid_resend_count` validation, which accepts 0
                    # (resends off for this blind) but rejects negative
                    # counts raw schema errors would otherwise reject
                    # untranslated.
                    probatio.Required(
                        CONF_MOVE_RESENDS,
                        default=current_data.get(
                            CONF_MOVE_RESENDS, MOVE_COMMAND_EXTRA_RESENDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Required(
                        CONF_STOP_RESENDS,
                        default=current_data.get(
                            CONF_STOP_RESENDS, STOP_COMMAND_EXTRA_RESENDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=1,
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    # Same reasoning as the resend-count fields above, for
                    # this step's own `invalid_resend_delay` validation
                    # instead - 0 (no wait between resends) is accepted,
                    # only a negative delay is not. The 0.01 step is kept
                    # in sync with the matching rounding at parse time
                    # above.
                    probatio.Required(
                        CONF_MOVE_RESEND_DELAY,
                        default=current_data.get(
                            CONF_MOVE_RESEND_DELAY, MOVE_COMMAND_RESEND_DELAY_SECONDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    probatio.Required(
                        CONF_STOP_RESEND_DELAY,
                        default=current_data.get(
                            CONF_STOP_RESEND_DELAY, STOP_COMMAND_RESEND_DELAY_SECONDS
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            step=0.01,
                            unit_of_measurement="s",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_calibrate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Run calibration for the selected blind subentry."""
        handler = self._get_calibration_handler()
        handler.disable_subentry_creation()

        subentry = self._get_reconfigure_subentry()
        command_device_id = subentry.data.get(
            CONF_COMMAND_DEVICE_ID, subentry.data.get(CONF_DEVICE_ID)
        )
        command_enum = subentry.data.get(
            CONF_COMMAND_ENUM, subentry.data.get(CONF_DEVICE_ENUM)
        )
        status_device_id = subentry.data.get(CONF_STATUS_DEVICE_ID, command_device_id)
        status_enum = subentry.data.get(CONF_STATUS_ENUM, command_enum)
        # The enum halves need the same guard as the device_id halves just
        # above: a subentry missing both CONF_COMMAND_ENUM/CONF_DEVICE_ENUM
        # (or their status equivalents) leaves command_enum/status_enum
        # None, which would otherwise reach handler.set_selected_device()
        # and from there the serial payload itself unchecked.
        if (
            not command_device_id
            or not status_device_id
            or not command_enum
            or not status_enum
        ):
            return self.async_abort(reason="device_not_found")

        stable_id = (
            subentry.unique_id
            if isinstance(subentry.unique_id, str) and subentry.unique_id
            else command_device_id
        )
        device_name = subentry.title or _runtime_translation_text(
            self.hass, "device_fallback_name", device_id=stable_id
        )
        handler.set_selected_device(
            {
                "id": status_device_id,
                "entity_id": stable_id,
                "name": device_name,
                CONF_OPEN_TIME: subentry.data.get(CONF_OPEN_TIME),
                CONF_CLOSE_TIME: subentry.data.get(CONF_CLOSE_TIME),
                CONF_INVERT_DIRECTION: subentry.data.get(CONF_INVERT_DIRECTION, False),
                "enum": status_enum,
                # Excludes only this same subentry - its own not-yet-
                # reconfirmed identity must never be treated as "foreign"
                # (see _foreign_capture_device_ids()'s own docstring).
                "foreign_capture_device_ids": _foreign_capture_device_ids(
                    self._get_entry(), exclude_subentry_id=subentry.subentry_id
                ),
                # Same exclude_subentry_id reasoning as just above, for the
                # bare-device_id set instead - this blind's own already-
                # confirmed motor device_id must not count against itself
                # on recalibration (see _foreign_capture_known_device_ids()'s
                # own docstring).
                "known_elsewhere_device_ids": _foreign_capture_known_device_ids(
                    self._get_entry(), exclude_subentry_id=subentry.subentry_id
                ),
                # Full command identity for _notify_calibration_completed()
                # to hand off to cover.py's _handle_calibration_completed() -
                # stable_id alone is not enough here: a subentry paired
                # before the composite unique_id fix still carries a bare,
                # device_id-only one (see that fix's own comment above), so
                # two channels of the same multi-channel remote could share
                # it and both update on one's recalibration. Found in review.
                "command_device_id": str(command_device_id).strip().upper(),
                "command_enum": str(command_enum).strip().upper().zfill(2),
            }
        )

        return await self._await_subentry_result(
            handler.async_step_calibration_initial_state(user_input)
        )

    # Delegate all calibration steps to the handler
    async def async_step_calibration_initial_state(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Delegate to calibration handler."""
        handler = self._get_calibration_handler()
        return await self._await_subentry_result(
            handler.async_step_calibration_initial_state(user_input)
        )

    async def async_step_calibration_open_instruction(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Delegate to calibration handler."""
        handler = self._get_calibration_handler()
        return await self._await_subentry_result(
            handler.async_step_calibration_open_instruction(user_input)
        )

    async def async_step_calibration_close_instruction(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Delegate to calibration handler."""
        handler = self._get_calibration_handler()
        return await self._await_subentry_result(
            handler.async_step_calibration_close_instruction(user_input)
        )

    async def async_step_calibration_complete(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Delegate to calibration handler (handler now creates entry)."""
        handler = self._get_calibration_handler()
        return await self._await_subentry_result(
            handler.async_step_calibration_complete(user_input)
        )

    async def async_step_calibration_timeout_choice(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose whether to retry a timed-out calibration leg or switch
        to entering travel times manually.

        All four of `CalibrationFlowHandler`'s own timeout branches
        (`options_flow_calibration.py`, open/close leg x movement-start/
        stop wait) call `self.flow.async_show_menu(step_id=
        "calibration_timeout_choice", ...)` directly on this flow.
        This needs its own step_id-matching method for the same reason
        async_step_calibration_method_choice() does (see its own
        docstring): Home Assistant's flow manager validates every
        emitted result's step_id against a real async_step_<id> method
        on this handler, even for a menu, so without this method every
        one of those four timeout branches would crash with UnknownStep
        instead of ever showing the choice. Shown
        again unchanged if the flow is ever resumed on this step; the
        two options are dispatched straight to async_step_calibration_
        retry()/async_step_manual_times() by Home Assistant itself, not
        by this method.
        """
        return self.async_show_menu(
            step_id="calibration_timeout_choice",
            menu_options=["calibration_retry", "manual_times"],
        )

    async def async_step_calibration_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Delegate to calibration handler.

        The "retry" option on calibration_timeout_choice's own menu (Issue
        #77) - Home Assistant's menu machinery calls this directly by name,
        the same way it already calls async_step_test_motor()/async_step_
        manual_times() for calibration_method_choice's own menu options (see
        that method's own docstring for the full explanation of why a menu
        needs this). Unlike async_step_test_success()'s own call into
        async_step_calibration_initial_state() - that is an ordinary Python call
        this class makes from within one step's body, not Home Assistant
        dispatching a menu option by name: test_success is a plain
        confirmation form, not a menu, as its own docstring says.
        """
        handler = self._get_calibration_handler()
        return await self._await_subentry_result(
            handler.async_step_calibration_retry(user_input)
        )


class SchellenbergGroupSubentryFlow(ConfigSubentryFlow):
    """Flow for adding a group cover (GimpArm/schellenberg_usb#117).

    A Schellenberg remote has no button actually labeled "group key" -
    that is this codebase's own name for what happens when a single
    channel is taught to several motors at once as an extra remote
    channel: reaching that channel (by repeatedly pressing the remote's
    channel-select button) and then pressing its up or down button moves
    every motor taught to it with one RF frame, reusing the remote's own
    sender device_id but a different enum than any individual channel -
    see api.py's _find_group_registrations() for the full
    reverse-engineered rule and cover.py's SchellenbergCover for how an
    existing blind reacts to it as a secondary identity's frame. That
    recognition half is unrelated to this flow and stays unchanged.

    This flow is the other half of that feature: a brand-new entity that
    *sends* a group-key-shaped frame itself, moving several already-paired
    blinds together with one command. **Redesigned in review** (GimpArm/
    schellenberg_usb#117): the original version of this flow listened for
    and recorded a real remote's own group-key identity (api.py's
    async_discover_status_identities()), on the premise that a member
    blind's own saved command identity could later be matched against it,
    and that control_blind() could transmit under that captured identity.
    Neither holds for a real, stick-paired motor: whatever this stick
    actually transmits a blind's commands as is always this stick's own
    fixed hub_id (api.py's hub_id property) plus an enum, the same sender
    identity for every blind on this hub regardless of what that blind's
    own persisted command_device_id happens to say - an individually-
    paired blind's command_device_id can be a real remote's own address
    (see hub_id's own docstring in api.py for why that field is pure
    receive-side bookkeeping, never anything this stick transmits), but
    that stored value is never read when building an outgoing payload,
    which carries only an enum, never a device_id - so this stick can
    never transmit *as* a captured remote either way. A captured
    real-remote identity could therefore never actually be matched
    against a member's own identity in any meaningful way, nor could the
    group cover ever actually address real hardware taught only to that
    captured identity.

    This flow now TEACHES a freshly reserved shared channel directly to
    each member's own motor instead - the exact same teach_60/finish_40
    mechanism api.pair_device_and_wait() already uses for an individual
    blind's first-time pairing, just with one enum (identities.
    reserve_group_enum(), from the 0x01-0x0F range set aside for group
    channels) taught to several motors in turn rather than each motor
    getting its own unique one. Since this stick only ever transmits
    under its own hub_id (see above), the resulting group cover's own
    control_blind() calls genuinely move every motor taught that enum -
    there is no remaining identity mismatch to work around.

    Steps: a name (`user`); then the member shutters (`members` - a plain
    multi-select of this hub's own live blind subentries, no longer
    pre-selected or validated against any captured identity, since any
    already-paired blind can be taught the shared channel regardless of
    its own existing identity); then one `teach` form per selected
    member, confirming after each that the person has put that specific
    motor into program mode. No reconfigure support - see the second
    "Fixed" paragraph below for why - so creating a new group is the only
    way into this flow; there is nothing to edit afterward.

    **Fixed, traced from a real installation's two blinds that stopped
    responding to their own individual commands right after joining a
    group:** teaching a member's motor this group's shared channel can
    replace its existing individual binding instead of adding a second,
    independent one alongside it - confirmed where program mode was
    entered via the motor's own physical button; reported, but not
    independently verifiable by software, to instead preserve the
    existing binding where program mode was entered via an already-paired
    remote's own button plus a stop command (see the `teach` step's own
    description for how this is explained to the person, motor by motor).
    Since this integration has no way to confirm afterward which method
    was used or what a given motor actually did, the risk is treated as
    real regardless of method. `async_step_members()` now removes a
    member's own blind subentry itself for every member about to be
    taught, the moment that form's own Continue button is pressed - not
    once each one's own teach later succeeds (see that method's own
    docstring for the trade-off that ordering accepts) - rather than
    leaving behind a cover entity whose motor may no longer answer to it.

    **Second fix, found reviewing the first:** a taught member no longer
    existing as a selectable blind subentry afterward did not just mean
    it could never again be re-added if dropped - it broke reconfigure
    entirely. `_member_options()` only ever lists this hub's own live
    blind subentries, so a reconfigure's own pre-filled default (the
    group's real, already-taught members) was never a subset of that same
    form's own valid options; Home Assistant's selector validation
    rejects resubmitting it unchanged - even just to rename the group or
    retrain with the same members - before this flow's own code ever
    runs. There is no partial fix that keeps reconfigure working for a
    group with any real members short of inventing a way to represent an
    intentionally-deleted member as if it still existed, so `async_step_
    reconfigure()`, `async_step_identity_choice()`, `async_step_retrain()`
    and `async_step_keep_identity()` are removed entirely instead:
    renaming a group or changing its membership now means deleting and
    recreating the subentry.

    Still no live-motor test and no calibration of any kind - the
    resulting entity still has no position of its own to calibrate
    against in the first place (see SchellenbergGroupCover's own
    docstring in cover.py) - but, unlike before this redesign, a teach
    attempt that times out lets the person retry that same motor rather
    than aborting the whole flow: by the time a later member's teach
    could fail, the "no unteach" one-way nature of what was already sent
    to earlier members' motors (see pair_device_and_wait()'s own comment)
    means an abort would discard this flow's own progress - the pending
    subentry save - while leaving those earlier motors already,
    irreversibly, taught the new channel on the hardware side. Retrying
    in place avoids that mismatch; only a hub reload/unload racing this
    flow (api.pairing_interrupted_by_disconnect) still aborts outright,
    the same as an individual blind's own pairing step does, since the
    entry or its runtime_data may no longer be valid to keep using.
    """

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the group being created.

        Mirrors SchellenbergPairingSubentryFlow's own `_pending_*`
        instance-attribute pattern (see that class's __init__ docstring)
        for the same reason: this flow's steps are spread across several
        async_step_* calls instead of one combined form, so state has to
        be carried on `self` between them rather than threaded through a
        single method's local variables.

        self._teach_member_names defaults to empty and is only ever populated
        by async_step_members() for members it is about to remove (see
        that method's own docstring on why their own subentries are
        deleted before teaching rather than after) - async_step_teach()
        reads it to still show the right title on a member whose subentry
        no longer exists by the time its own form is shown.
        """
        super().__init__()
        self._group_name: str | None = None
        self._group_device_id: str | None = None
        self._group_enum: str | None = None
        self._member_ids: list[str] = []
        self._members_to_teach: list[str] = []
        self._teach_member_names: dict[str, str] = {}
        self._teach_total: int = 0

    def _member_options(self) -> list[selector.SelectOptionDict]:
        """List every blind subentry of this hub as a selectable member.

        Options are each blind's own subentry_id, not its (device_id,
        enum) command identity: a group's members are specific, already-
        configured covers, not raw RF identities picked independently of
        any configured cover. Originally chosen so the saved member list
        would survive a member being re-paired onto a different RF
        channel later, the same way SchellenbergCover's own unique_id
        already does - moot in practice once a member is actually
        selected here, since async_step_members() immediately removes
        that same blind's own subentry (see CONF_GROUP_MEMBERS's own
        comment in const.py for where that leaves the saved list
        afterward).
        """
        entry = self._get_entry()
        return [
            selector.SelectOptionDict(value=subentry_id, label=subentry.title)
            for subentry_id, subentry in entry.subentries.items()
            if subentry.subentry_type == SUBENTRY_TYPE_BLIND
        ]

    def _existing_group_enums(self) -> list[str]:
        """Return every other group subentry's own saved CONF_GROUP_ENUM.

        Feeds identities.reserve_group_enum() so two different logical
        groups on the same hub never end up sharing one freshly-reserved
        enum. No `excluding` parameter is needed: this flow only ever
        creates a brand-new group now (see the class docstring's second
        "Fixed" paragraph), which has no subentry_id of its own yet to
        exclude.
        """
        entry = self._get_entry()
        return [
            str(subentry.data.get(CONF_GROUP_ENUM, ""))
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_GROUP
        ]

    def _existing_blind_enums(self) -> list[str]:
        """Return the command enum of every blind subentry on this hub.

        Fed into identities.reserve_group_enum() so a freshly reserved
        group channel is never a value some already-individually-paired
        blind's own enum reduces to (see that function's own docstring
        for why this matters even though the two ranges never overlap
        exactly).

        **Fixed:** this used to exclude any blind whose own stored
        command device_id differed from this hub's own api.hub_id, on
        the theory that such a blind - paired through a different
        stick, or via the superseded capture-based flow against a real
        remote's own address - could never collide with anything this
        hub's own group cover transmits. That theory is false: every
        blind's real on-air sender is this stick's own fixed hub_id
        regardless of its stored device_id (control_blind() always
        transmits as hub_id - the same hard protocol fact that motivated
        the docstring/comment audit elsewhere in this release), so a
        legacy-capture blind excluded here could still really collide on
        the wire with a freshly reserved group channel. Every blind
        subentry is therefore included now, unconditionally.

        Falls back to the legacy CONF_DEVICE_ENUM key, matching every
        other reader of a blind subentry's command identity in this file
        (e.g. _member_options()'s sibling helpers above).
        """
        entry = self._get_entry()
        return [
            str(
                subentry.data.get(CONF_COMMAND_ENUM)
                or subentry.data.get(CONF_DEVICE_ENUM, "")
            )
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_BLIND
        ]

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Collect the group's name; its members and channel follow next.

        No reconfigure support (see the class docstring's second "Fixed"
        paragraph for why) - this is always a brand-new group, so there is
        no existing name/channel/membership to pre-fill or branch on.
        """
        errors: dict[str, str] = {}
        group_name = ""

        if user_input is not None:
            group_name = str(user_input.get(CONF_GROUP_NAME, "")).strip()
            if not group_name:
                errors[CONF_GROUP_NAME] = "required"
            else:
                self._group_name = group_name
                return await self.async_step_members()

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_GROUP_NAME, default=group_name
                    ): selector.TextSelector(),
                }
            ),
            errors=errors,
        )

    async def async_step_members(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Select the group's member shutters.

        Reached straight from async_step_user() - this flow only ever
        creates a brand-new group now (see the class docstring's second
        "Fixed" paragraph), so there is no reconfigure path to share this
        step with and nothing to pre-fill the multi-select with.

        No longer pre-selected or cross-validated against any captured
        identity (see the class docstring for why that check could never
        actually hold) - just a plain multi-select of this hub's own live
        blind subentries. The only validation left is the member count: at
        least two are required (`group_needs_two_members`), exactly like
        before.

        On a valid submit: api.hub_id is checked first
        (`group_hub_id_unavailable` if it's None - the stick's own
        device-id query can fail without failing the connection, see that
        property's own docstring) since it is this group's device_id half,
        and nothing should be taught before it's known. A fresh enum is
        then reserved via identities.reserve_group_enum() over every
        *other* group subentry's own saved enum
        (self._existing_group_enums()) plus every blind subentry's own
        command enum (self._existing_blind_enums(), see that function's
        own docstring for why). Every selected member then needs the
        shared channel taught to its motor - with no reconfigure, there is
        no "already a member, already taught" case to exempt anyone from
        this, so async_step_teach() always runs next.

        **Fixed, traced from a real installation where two already-paired
        blinds stopped responding to their own individual commands after
        joining a group:** entering program mode via the motor's own
        physical button is confirmed to replace its existing individual
        pairing rather than add this group's shared channel alongside it;
        doing so instead via an already-paired remote's own button plus a
        stop command was reported to preserve it, but this integration has
        no way to confirm afterward which method was actually used on a
        given motor, or what that motor actually ended up doing either
        way (see the `teach` step's own description, the class docstring's
        first "Fixed" paragraph, and `SchellenbergGroupCover`'s own
        docstring in cover.py for the same point made there). The risk
        therefore has to be treated as real for every member taught here,
        not only the ones using the riskier method. A member's own blind
        subentry is therefore already *possibly* stale the moment it is
        confirmed here, not only once its own teach later succeeds - the
        motor's commitment to the group is effectively made right now, by
        pressing this form's own Continue button, not by whatever happens
        on the `teach` form after it. Every member about to be taught has
        its own title captured into self._teach_member_names
        (async_step_teach() has no other way to name it once this runs -
        and `_finish()` later persists this same dict as
        CONF_GROUP_MEMBER_NAMES, so diagnostics.py's own group diagnostics
        can keep naming it too, long after this flow instance itself is
        gone) and its own blind subentry removed via
        hass.config_entries.async_remove_subentry() - the same call Home
        Assistant's own subentry-delete action uses. That call itself
        clears the device/entity registry entries for that subentry (the
        same as it would for a person-initiated deletion) and also
        triggers the entry's existing update listener (__init__.py's
        _on_entry_updated), which reloads the hub so this integration's
        own live entities/in-memory state catch up; nothing bespoke needed
        here. This step's own description - shown right above this same
        Continue button - is where the deletion itself is explained to
        the person; the `teach` step's own description (shown once per
        member, right before that member's own motor is put into program
        mode) is where the two program-mode methods and their different
        risk are explained instead, since that is the step naming a
        specific motor. One deliberate trade-off worth being explicit
        about: this runs before any of those members' own teach attempts,
        so a member whose own later teach attempt is never completed
        (abandoned mid-retry, or the whole flow aborting on a disconnect)
        has already lost its individual subentry for a channel its motor
        may not have actually learned yet - accepted rather than deleting
        only after a confirmed success, so that the moment this form's
        Continue is pressed is the one single, predictable point where
        that happens, matching what this step's own description says.

        **Second fix, found reviewing the first:** this is also why
        reconfigure had to be removed entirely rather than patched - see
        the class docstring's second "Fixed" paragraph. A taught member's
        subentry is gone for good, so it could never again be a valid
        option in this same multi-select on a later reconfigure of this
        or any other group.
        """
        member_options = self._member_options()
        errors: dict[str, str] = {}
        members: list[str] = []

        if user_input is not None:
            members = list(user_input.get(CONF_GROUP_MEMBERS, []))
            if len(members) < 2:
                errors[CONF_GROUP_MEMBERS] = "group_needs_two_members"

            if not errors:
                self._member_ids = members
                api = self._get_entry().runtime_data
                if api.hub_id is None:
                    # _try_connect() can succeed even though the stick's
                    # own device-id query failed (it only logs that);
                    # catch it here, before anything is taught, rather
                    # than hitting _finish()'s own assertion after members
                    # are already, irreversibly, bound to a channel on
                    # real hardware.
                    errors[CONF_GROUP_MEMBERS] = "group_hub_id_unavailable"
                else:
                    reserved_enum = reserve_group_enum(
                        self._existing_group_enums(),
                        self._existing_blind_enums(),
                    )
                    if reserved_enum is None:
                        # Every one of the fifteen 0x01-0x0F channels is
                        # already in use by some other group, or ruled out
                        # because some individual blind's own enum reduces
                        # to it (see reserve_group_enum()'s own docstring)
                        # - expected to be rare, but a hard stop rather
                        # than silently reusing or colliding with a
                        # channel.
                        errors[CONF_GROUP_MEMBERS] = "group_no_free_channel"
                    else:
                        self._group_device_id = api.hub_id
                        self._group_enum = reserved_enum
                        self._members_to_teach = list(members)

            if not errors:
                self._teach_total = len(self._members_to_teach)
                entry = self._get_entry()
                for pending_id in self._members_to_teach:
                    pending_subentry = entry.subentries.get(pending_id)
                    if pending_subentry is not None:
                        self._teach_member_names[pending_id] = pending_subentry.title
                        self.hass.config_entries.async_remove_subentry(
                            entry, pending_id
                        )
                return await self.async_step_teach()

        return self.async_show_form(
            step_id="members",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_GROUP_MEMBERS, default=members
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=member_options,
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_teach(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Teach the shared channel to one member's motor, then recurse.

        self._members_to_teach holds every subentry_id still waiting to
        be taught this round, in selection order; this method always
        handles the FRONT of that list, popping it off only once
        api.pair_device_and_wait() actually confirms a motor responded,
        then calling itself again for whatever remains. Once every member
        has been taught and popped off, the now-empty list makes this
        method finish the flow instead (async_step_members() never calls
        here with an already-empty list - every selected member always
        needs teaching now that there is no reconfigure path to exempt an
        already-taught one, see that method's own docstring).

        Each form shown names the specific member (by its subentry title)
        the person needs to put into program mode right now, and how many
        are left, via description_placeholders - the same "only the
        intended motor must be listening" responsibility an individual
        blind's own first-time pairing already places on the person (see
        pair_device_and_wait()'s own docstring for why this method has no
        way to confirm *which* motor answered beyond it answering at all).

        A timeout (pair_device_and_wait() returning None) redisplays this
        same member's form with an error instead of aborting - see the
        class docstring for why that matters once more than one member is
        involved. A hub reload/unload racing this flow (api.pairing_
        interrupted_by_disconnect) still aborts outright, the same as an
        individual blind's own pairing step does.

        **Fixed, traced from a real installation where two already-paired
        blinds stopped responding to their own individual commands after
        being taught a group's shared channel:** a real motor does not
        keep its own individual (hub_id, enum) binding once this same
        hub's own identity teaches it a second, different enum in at
        least some cases - entering program mode via the motor's own
        button is known to replace it; whether entering it instead via an
        already-paired remote's button plus a stop command avoids that is
        not something software here can verify either way (see the
        `teach` step's own description, which is where this distinction
        is actually explained to the person, one motor at a time). Since
        that makes a member's own blind subentry *possibly* stale the
        moment it is *selected* here, not only once its teach later
        succeeds, and there is no way to confirm afterward which of the
        two actually happened on the motor, `async_step_members()`
        already removed it (see that method's own docstring) before this
        method ever runs for it, so a live `entry.subentries` lookup can
        no longer supply its name - `self._teach_member_names` is this
        method's only remaining source for it. `member_name`'s own
        fallback to the raw id (nothing else to show) is only ever
        reached for the pre-existing *external*-deletion race
        `test_group_flow_members_step_tolerates_a_stale_member_id` covers,
        never for the ordinary path now.
        """
        if not self._members_to_teach:
            return self._finish()

        entry = self._get_entry()
        member_id = self._members_to_teach[0]
        member_name = self._teach_member_names.get(member_id, member_id)
        current_index = self._teach_total - len(self._members_to_teach) + 1
        placeholders = {
            "member_name": member_name,
            "current": str(current_index),
            "total": str(self._teach_total),
        }

        if user_input is None:
            return self.async_show_form(
                step_id="teach",
                data_schema=probatio.Schema({}),
                description_placeholders=placeholders,
            )

        api = entry.runtime_data
        assert self._group_enum is not None
        pairing_result = await api.pair_device_and_wait(device_enum=self._group_enum)
        if pairing_result is None:
            if api.pairing_interrupted_by_disconnect:
                return self.async_abort(reason="pairing_interrupted_by_disconnect")
            return self.async_show_form(
                step_id="teach",
                data_schema=probatio.Schema({}),
                errors={"base": "group_teach_timeout"},
                description_placeholders=placeholders,
            )

        self._members_to_teach.pop(0)
        return await self.async_step_teach()

    def _finish(self) -> SubentryFlowResult:
        """Save the new group subentry with its name/members/channel.

        Reached from async_step_teach() once every selected member has
        been taught the shared channel - the only ending this flow has
        now that there is no reconfigure path to update an existing
        subentry instead (see the class docstring's second "Fixed"
        paragraph).

        CONF_GROUP_MEMBER_NAMES persists a copy of self._teach_member_names
        here (see async_step_members()'s own docstring for why that dict
        exists at all) purely so diagnostics.py's own group diagnostics can
        still show each member's name once this flow instance - the only
        place that dict ever otherwise lived - is gone; CONF_GROUP_MEMBERS
        alone stops resolving to anything live the instant each member's
        own subentry is removed, see that field's own comment in const.py.
        """
        assert self._group_name is not None
        assert self._group_device_id is not None
        assert self._group_enum is not None
        data = {
            CONF_GROUP_NAME: self._group_name,
            CONF_GROUP_MEMBERS: self._member_ids,
            CONF_GROUP_MEMBER_NAMES: dict(self._teach_member_names),
            CONF_GROUP_DEVICE_ID: self._group_device_id,
            CONF_GROUP_ENUM: self._group_enum,
        }
        return self.async_create_entry(title=self._group_name, data=data)
