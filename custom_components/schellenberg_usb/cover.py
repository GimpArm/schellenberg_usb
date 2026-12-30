"""Cover platform for Schellenberg USB."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_POSITION,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .api import MoveCancelled, SchellenbergUsbApi, StopOutcome
from .blind_id import normalize_blind_id
from .const import (
    AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS,
    CMD_DOWN,
    CMD_UP,
    CONF_BLIND_ID,
    CONF_CLOSE_TIME,
    CONF_COMMAND_DEVICE_ID,
    CONF_COMMAND_ENUM,
    CONF_DEVICE_ENUM,
    CONF_DEVICE_ID,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_ENUM,
    CONF_INITIAL_POSITION,
    CONF_INVERT_DIRECTION,
    CONF_LAST_CONFIRMED_POSITION,
    CONF_MOVE_RESEND_DELAY,
    CONF_MOVE_RESENDS,
    CONF_OPEN_TIME,
    CONF_SECONDARY_STATUS_IDENTITIES,
    CONF_SERIAL_PORT,
    CONF_STATUS_DEVICE_ID,
    CONF_STATUS_ENUM,
    CONF_STATUS_IDENTITY_SOURCE,
    CONF_STOP_RESEND_DELAY,
    CONF_STOP_RESENDS,
    DEFAULT_TRAVEL_TIME_SECONDS,
    DOMAIN,
    EVENT_STARTED_MOVING_DOWN,
    EVENT_STARTED_MOVING_UP,
    EVENT_STOPPED,
    MAX_STOP_LEAD_PERCENT,
    MOVE_COMMAND_EXTRA_RESENDS,
    MOVE_COMMAND_RESEND_DELAY_SECONDS,
    NEAR_END_STOP_SNAP_TOLERANCE_PERCENT,
    POSITION_UPDATE_LOOP_TIMEOUT_SECONDS,
    SIGNAL_CALIBRATION_COMPLETED,
    SIGNAL_DEVICE_EVENT,
    SIGNAL_GROUP_DEVICE_EVENT,
    SIGNAL_GROUP_IDENTITY_UPDATED,
    SIGNAL_INVERT_DIRECTION_UPDATED,
    SIGNAL_MANUAL_POSITION_SYNC,
    SIGNAL_MOTOR_POSITION,
    SIGNAL_STICK_STATUS_UPDATED,
    STATUS_IDENTITY_SOURCE_UNKNOWN,
    STOP_COMMAND_EXTRA_RESENDS,
    STOP_COMMAND_LATENCY_SECONDS,
    STOP_COMMAND_RESEND_DELAY_SECONDS,
    SUBENTRY_TYPE_BLIND,
    SUBENTRY_TYPE_GROUP,
    SchellenbergConfigEntry,
    resolve_direction_command,
)
from .device_registry_compat import (
    async_device_on_subentry_compat,
    async_get_device_by_identifier_compat,
    async_reassign_device_subentry_compat,
)
from .identities import normalize_status_identities, normalize_status_identity
from .runtime_translation_text import (
    runtime_translation_text as _runtime_translation_text,
)
from .runtime_translation_text import translate_block_reason as _translate_block_reason
from .runtime_translation_text import translate_phrase as _translate_phrase

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SchellenbergConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up cover entities from the hub's saved blind subentries.

    **Fixed:** this docstring used to also claim it backfills stable
    blind IDs and forwards setup to the cover/sensor/switch platforms -
    both stale. Backfilling (claim_blind_id() via __init__.py's own
    _async_backfill_blind_ids()) runs once, hub-wide, in __init__.py
    before async_forward_entry_setups() ever calls here - by the time
    this runs it only reads each subentry's already-backfilled unique_id
    (see stable_device_id's own fallback below). And this function IS
    the cover platform's own async_setup_entry(), called BY that
    forwarding, not something that itself forwards to it.
    Resolves each blind's stable device ID (falling back to legacy
    device/enum fields for pre-migration blinds) and creates or
    reassigns its own per-blind device registry device.

    Also creates one SchellenbergGroupCover for every saved
    SUBENTRY_TYPE_GROUP subentry it finds, independently of how many (if
    any) SUBENTRY_TYPE_BLIND subentries exist - this group-subentry setup
    is never skipped just because the hub happens to have zero blind
    subentries left (e.g. every member blind was deleted while its own
    group subentry, independently removable in Home Assistant, survives
    behind as orphaned data).
    """
    try:
        _LOGGER.info("Cover platform async_setup_entry called for: %s", entry.entry_id)
        _LOGGER.debug("Entry data: %s", entry.data)

        if CONF_SERIAL_PORT not in entry.data:
            _LOGGER.warning(
                "Cover platform called for non-hub entry %s, ignoring", entry.entry_id
            )
            return

        _LOGGER.info("Setting up cover for hub entry: %s", entry.title)
        device_registry = dr.async_get(hass)
        entity_registry = er.async_get(hass)
        api = entry.runtime_data

        subentries = [
            subentry
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_BLIND
        ]
        _LOGGER.info("Hub has %d saved blind subentries", len(subentries))

        if not subentries:
            _LOGGER.info("No saved blind subentries found for hub")
        else:
            _LOGGER.info("Loading %d saved Schellenberg blinds", len(subentries))

            for subentry in subentries:
                legacy_device_id = subentry.data.get(CONF_DEVICE_ID)
                legacy_device_enum = subentry.data.get(CONF_DEVICE_ENUM)
                command_device_id = (
                    subentry.data.get(CONF_COMMAND_DEVICE_ID) or legacy_device_id
                )
                command_enum = (
                    subentry.data.get(CONF_COMMAND_ENUM) or legacy_device_enum
                )
                status_identity_source = subentry.data.get(CONF_STATUS_IDENTITY_SOURCE)
                if status_identity_source == STATUS_IDENTITY_SOURCE_UNKNOWN:
                    # UNKNOWN status-identity source means no confirmed primary
                    # identity yet; null the stale CONF_STATUS_DEVICE_ID/ENUM fields
                    # too rather than re-registering an identity that is no longer
                    # trusted.
                    status_device_id = None
                    status_enum = None
                else:
                    status_device_id = (
                        subentry.data.get(CONF_STATUS_DEVICE_ID)
                        or legacy_device_id
                        or command_device_id
                    )
                    status_enum = (
                        subentry.data.get(CONF_STATUS_ENUM)
                        or legacy_device_enum
                        or command_enum
                    )
                secondary_status_identities = normalize_status_identities(
                    subentry.data.get(CONF_SECONDARY_STATUS_IDENTITIES)
                )
                subentry_unique_id = getattr(subentry, "unique_id", None)
                stable_device_id = (
                    subentry_unique_id
                    if isinstance(subentry_unique_id, str) and subentry_unique_id
                    else legacy_device_id or command_device_id
                )
                device_name = subentry.title

                if not all(
                    (
                        stable_device_id,
                        command_device_id,
                        command_enum,
                    )
                ):
                    _LOGGER.debug(
                        "Skipping subentry %s (type=%s) with incomplete"
                        " command identity",
                        subentry.subentry_id,
                        getattr(subentry, "subentry_type", "unknown"),
                    )
                    continue

                stable_device_id = str(stable_device_id)
                command_device_id = str(command_device_id).strip().upper()
                command_enum = str(command_enum).strip().upper().zfill(2)
                if status_device_id is not None and status_enum is not None:
                    status_device_id = str(status_device_id).strip().upper()
                    status_enum = str(status_enum).strip().upper().zfill(2)
                else:
                    status_device_id = None
                    status_enum = None
                blind_id = normalize_blind_id(subentry.data.get(CONF_BLIND_ID)) or str(
                    subentry.subentry_id or stable_device_id
                )

                entity_unique_id = f"{DOMAIN}_blind_{blind_id}"
                existing_entity_id = entity_registry.async_get_entity_id(
                    "cover", DOMAIN, entity_unique_id
                )
                # Captured before the legacy-unique_id fallback below can mark
                # existing_entity_id True - False only means "this stable unique ID
                # was never registered before", not "this is a brand-new pairing".
                is_newly_registered_entity = existing_entity_id is None
                if existing_entity_id is None:
                    for legacy_unique_id in dict.fromkeys(
                        (
                            f"schellenberg_{stable_device_id}",
                            f"schellenberg_{command_device_id}",
                        )
                    ):
                        legacy_entity_id = entity_registry.async_get_entity_id(
                            "cover", DOMAIN, legacy_unique_id
                        )
                        if legacy_entity_id is None:
                            continue
                        entity_registry.async_update_entity(
                            legacy_entity_id,
                            new_unique_id=entity_unique_id,
                            config_subentry_id=subentry.subentry_id,
                        )
                        existing_entity_id = legacy_entity_id
                        _LOGGER.info(
                            "Migrated cover entity %s from %s to stable blind ID %s",
                            legacy_entity_id,
                            legacy_unique_id,
                            blind_id,
                        )
                        break

                if existing_entity_id:
                    entry_entity = entity_registry.entities[existing_entity_id]
                    if entry_entity.config_subentry_id != subentry.subentry_id:
                        _LOGGER.info(
                            "Updating existing cover entity %s to subentry %s",
                            existing_entity_id,
                            subentry.subentry_id,
                        )
                        entity_registry.async_update_entity(
                            existing_entity_id,
                            config_subentry_id=subentry.subentry_id,
                        )
                    _LOGGER.debug(
                        "Re-instantiating cover entity object for existing "
                        "registry entry %s",
                        existing_entity_id,
                    )

                # Device identifiers are scoped per config entry since HA 2026.9;
                # see device_registry_compat.py for the lookup that works on older
                # releases too.
                device = async_get_device_by_identifier_compat(
                    device_registry, (DOMAIN, stable_device_id), entry.entry_id
                )

                primary_status_text = (
                    f"{status_device_id}/{status_enum}"
                    if status_device_id
                    else _runtime_translation_text(hass, "unknown_label")
                )
                current_model = _runtime_translation_text(
                    hass,
                    "device_model_motor",
                    command_device_id=command_device_id,
                    command_enum=command_enum,
                    primary_status_text=primary_status_text,
                    secondary_count=len(secondary_status_identities),
                )
                if device is None:
                    device = device_registry.async_get_or_create(
                        config_entry_id=entry.entry_id,
                        config_subentry_id=subentry.subentry_id,
                        identifiers={(DOMAIN, stable_device_id)},
                        name=device_name,
                        manufacturer="Schellenberg",
                        model=current_model,
                    )
                else:
                    if not async_device_on_subentry_compat(
                        device, entry.entry_id, subentry.subentry_id
                    ):
                        async_reassign_device_subentry_compat(
                            device_registry,
                            device,
                            entry.entry_id,
                            subentry.subentry_id,
                        )
                    # device_name/current_model are recomputed from the subentry's
                    # current data on every setup/reload, but the device registry entry
                    # itself is only written here - without this sync, editing a
                    # blind's name or status identity never reached the device page.
                    # Guarded by the equality check so an ordinary reload with no real
                    # change never writes to the registry.
                    if device.name != device_name or device.model != current_model:
                        device_registry.async_update_device(
                            device.id,
                            name=device_name,
                            model=current_model,
                        )
                stable_device_registry_id = device.id
                _LOGGER.debug(
                    "Created/updated device %s for paired device %s",
                    stable_device_registry_id,
                    stable_device_id,
                )

                api.register_entity(
                    status_device_id,
                    status_enum,
                    device_name,
                    command_device_id=command_device_id,
                    command_enum=command_enum,
                    secondary_status_identities=secondary_status_identities,
                )

                _LOGGER.debug("Creating cover entity for device %s", stable_device_id)
                async_add_entities(
                    [
                        SchellenbergCover(
                            api=api,
                            device_id=stable_device_id,
                            device_enum=command_enum,
                            device_name=device_name,
                            blind_id=blind_id,
                            device_data=subentry.data,
                            config_entry_id=entry.entry_id,
                            command_device_id=command_device_id,
                            status_device_id=status_device_id,
                            status_enum=status_enum,
                            status_identity_source=str(
                                status_identity_source or "legacy"
                            ),
                            secondary_status_identities=secondary_status_identities,
                            invert_direction=bool(
                                subentry.data.get(CONF_INVERT_DIRECTION, False)
                            ),
                            is_newly_registered_entity=is_newly_registered_entity,
                            config_subentry_id=subentry.subentry_id,
                        )
                    ],
                    config_subentry_id=subentry.subentry_id,
                )

        group_subentries = [
            subentry
            for subentry in entry.subentries.values()
            if subentry.subentry_type == SUBENTRY_TYPE_GROUP
        ]
        for group_subentry in group_subentries:
            # subentry.title, not CONF_GROUP_NAME - see __init__.py's
            # _push_subentry_rename() for why the latter can go stale
            # after a title-only rename through Home Assistant's own
            # generic subentry-rename action.
            group_name = group_subentry.title
            group_device_id = str(
                group_subentry.data.get(CONF_GROUP_DEVICE_ID, "")
            ).upper()
            group_enum = str(group_subentry.data.get(CONF_GROUP_ENUM, "")).upper()
            if not group_device_id or not group_enum:
                _LOGGER.debug(
                    "Skipping group subentry %s with incomplete shared identity",
                    group_subentry.subentry_id,
                )
                continue

            # Each group cover gets its own small device registry entry,
            # keyed by its own subentry_id (unlike a blind's device, keyed
            # by its stable device_id - a group cover has no RF device of
            # its own to be keyed by, only the shared channel taught to
            # its members' own motors). "model" goes through
            # runtime_translation_text.py's "device_model_group" key, the
            # same translated-at-runtime mechanism cover.py's own blind
            # devices already use via "device_model_motor" just above -
            # this used to be a hard-coded English literal, found and
            # fixed in review.
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                config_subentry_id=group_subentry.subentry_id,
                identifiers={(DOMAIN, f"group_{group_subentry.subentry_id}")},
                name=group_name,
                manufacturer="Schellenberg",
                model=_runtime_translation_text(hass, "device_model_group"),
            )

            async_add_entities(
                [
                    SchellenbergGroupCover(
                        api=api,
                        subentry_id=group_subentry.subentry_id,
                        group_name=group_name,
                        group_device_id=group_device_id,
                        group_enum=group_enum,
                    )
                ],
                config_subentry_id=group_subentry.subentry_id,
            )
    except Exception:
        _LOGGER.exception("Error setting up cover platform")
        raise


class SchellenbergCover(CoverEntity, RestoreEntity):
    """Representation of a single Schellenberg-controlled roller shutter/blind.

    While moving, position is estimated from elapsed time against a
    calibrated (or default) travel time, since no "sl" motor-position
    report arrives until the motor has come to a stop. That estimate is
    then resynchronized whenever a status broadcast, manual sync,
    calibration event, or - once the motor reports itself stopped - a
    motor position report (see _handle_motor_position()) provides a more
    authoritative data point.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False

    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(
        self,
        api: SchellenbergUsbApi,
        device_id: str,
        device_enum: str,
        device_name: str,
        blind_id: str | None = None,
        device_data: Mapping[str, Any] | None = None,
        config_entry_id: str | None = None,
        config_subentry_id: str | None = None,
        command_device_id: str | None = None,
        status_device_id: str | None = None,
        status_enum: str | None = None,
        status_identity_source: str | None = None,
        secondary_status_identities: object = None,
        invert_direction: bool = False,
        is_newly_registered_entity: bool = False,
    ) -> None:
        """Initialize the cover entity from its config subentry data.

        is_newly_registered_entity is True only the first time this blind's
        stable unique ID is set up (see async_setup_entry); it defaults to
        False so a SchellenbergCover built directly (as tests do) gets the
        safe "trust restored state" behavior unless a test opts in.
        """
        self._api = api
        self._device_id = device_id
        self._command_device_id = command_device_id or device_id
        self._command_enum = device_enum
        self._status_identity_source = status_identity_source or "legacy"
        if self._status_identity_source == STATUS_IDENTITY_SOURCE_UNKNOWN:
            primary_identity = None
        else:
            primary_identity = normalize_status_identity(
                status_device_id or self._command_device_id,
                status_enum or device_enum,
            )
        self._status_device_id: str | None
        self._status_enum: str | None
        if primary_identity is None:
            self._status_device_id = None
            self._status_enum = None
        else:
            self._status_device_id, self._status_enum = primary_identity
        secondary_source = secondary_status_identities
        if secondary_source is None and device_data is not None:
            secondary_source = device_data.get(CONF_SECONDARY_STATUS_IDENTITIES)
        primary_identity = normalize_status_identity(
            self._status_device_id, self._status_enum
        )
        self._secondary_status_identities = tuple(
            identity
            for identity in normalize_status_identities(secondary_source)
            if identity != primary_identity
        )
        self._invert_direction = invert_direction
        self._config_entry_id = config_entry_id
        self._config_subentry_id = config_subentry_id
        blind_id_source = blind_id
        if blind_id_source is None and device_data is not None:
            blind_id_source = device_data.get(CONF_BLIND_ID)
        self._blind_id = normalize_blind_id(blind_id_source) or str(
            blind_id_source or device_id
        )

        self._attr_unique_id = f"{DOMAIN}_blind_{self._blind_id}"
        self._device_name = device_name
        self._attr_name = None
        self._attr_is_closed = None
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._attr_current_cover_position: int | None = None

        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, device_id)},
        )

        device_data_dict = dict(device_data) if device_data is not None else {}
        self._travel_time_open: float = device_data_dict.get(
            CONF_OPEN_TIME, DEFAULT_TRAVEL_TIME_SECONDS
        )
        self._travel_time_close: float = device_data_dict.get(
            CONF_CLOSE_TIME, DEFAULT_TRAVEL_TIME_SECONDS
        )
        # Per-blind overrides of MOVE_COMMAND_EXTRA_RESENDS/STOP_COMMAND_
        # EXTRA_RESENDS and MOVE_COMMAND_RESEND_DELAY_SECONDS/STOP_COMMAND_
        # RESEND_DELAY_SECONDS (api.py/const.py) - absent for any blind that
        # has never set its own value via config_flow.py's edit step, in
        # which case this falls back to that same global default, mirroring
        # the travel-time fallback just above. Passed explicitly into
        # api.py's control_blind_with_retry()/control_blind_stop() below
        # rather than read there directly, since api.py has no reference to
        # config entries/subentries at all (see its own __init__) - this is
        # the one place with access to both this blind's own subentry data
        # and every api.py call site that needs it.
        self._move_resends: int = device_data_dict.get(
            CONF_MOVE_RESENDS, MOVE_COMMAND_EXTRA_RESENDS
        )
        self._stop_resends: int = device_data_dict.get(
            CONF_STOP_RESENDS, STOP_COMMAND_EXTRA_RESENDS
        )
        self._move_resend_delay: float = device_data_dict.get(
            CONF_MOVE_RESEND_DELAY, MOVE_COMMAND_RESEND_DELAY_SECONDS
        )
        self._stop_resend_delay: float = device_data_dict.get(
            CONF_STOP_RESEND_DELAY, STOP_COMMAND_RESEND_DELAY_SECONDS
        )
        # This blind's own persisted CONF_INITIAL_POSITION startup
        # fallback, set by pairing, calibration, manual entry, or a
        # Developer Tools position sync. None only for a blind paired
        # before this field existed - see the "nothing to restore" branch
        # of async_added_to_hass() below for what happens then.
        self._initial_position_from_calibration: int | None = device_data_dict.get(
            CONF_INITIAL_POSITION
        )
        # This blind's own last-confirmed-position backup (see that
        # constant's own comment in const.py) - consulted in
        # async_added_to_hass() only when Home Assistant's own restore_state
        # has nothing for this entity, before falling all the way back to
        # the calibration anchor above. Kept current by _record_position_
        # update()'s own durable=True call sites; never by a Developer
        # Tools manual sync.
        self._last_confirmed_position_from_config: int | None = device_data_dict.get(
            CONF_LAST_CONFIRMED_POSITION
        )
        self._is_newly_registered_entity = is_newly_registered_entity
        self._move_start_time: float | None = None
        self._move_start_position: int | None = None
        # Mirrors self._move_start_position at the moment a move starts.
        # Unlike it, not cleared when that move concludes - only
        # overwritten the next time a move actually starts, or explicitly
        # cleared by _handle_manual_position_sync()/_handle_calibration_
        # completed() (either one redefines "where the cover is"
        # independently of any move tracked before it). Diagnostics
        # previous_position reads this instead of self._move_start_position
        # at every site that wants "where did this move begin", once
        # self._move_start_position/_move_start_time are already cleared
        # for tracking purposes - see self._move_start_report_pending just
        # below for which sites get to read it.
        self._last_known_move_start_position: int | None = None
        # True from the moment a move actually starts until a DEVICE-
        # CONFIRMED conclusion (a STOPPED echo, a motor's own delayed "sl"
        # report) or an unconfirmed/unknown-outcome conclusion (loop
        # timeout, backstop exhausted, a guessed direction never
        # confirmed, a reversal whose own takeover write never reached the
        # stick) reads self._last_known_move_start_position above and
        # flips this False. async_stop_cover()'s own report and the
        # position loop's own target-reached report (sent right after
        # their own control_blind_stop() call, or - for a
        # set_cover_position(0)/(100) call reaching that endstop naturally
        # - with no stop sent at all) read it too, but deliberately do NOT
        # consume it (found in review, K1): the first two are optimistic,
        # sent before a motor echo for the same stop can arrive, so
        # leaving this True lets that later, more authoritative echo still
        # report the real start instead of falling back to the live
        # position; the third never had a stop to echo in the first place,
        # but is left alone for the same reason and the same uniform
        # handling. Once consumed by a genuine device-confirmed echo, a
        # further report for the SAME concluded move, or an unrelated
        # later one (a stray echo on an already-idle cover, a motor
        # resending its own "sl" frame hours later), finds this already
        # False and falls back to the live position instead, rather than
        # keep re-showing an ever-older move's own start forever, since
        # self._last_known_move_start_position is never cleared on its
        # own (only overwritten by the next move's own start, or
        # explicitly cleared by _handle_manual_position_sync()/
        # _handle_calibration_completed() - see that attribute's own
        # comment above).
        #
        # Known, accepted gap (see CHANGELOG.md), not fixed here: for a
        # motor that never echoes a stop at all, none of the three
        # optimistic/non-stop sites above is ever followed by a
        # device-confirmed consumer, so this stays True indefinitely -
        # until the next move actually starts, a manual sync, or a
        # calibration - and a later, genuinely unrelated report (e.g. an
        # unconnected stop on an already-idle cover) can then wrongly show
        # that older move's own start instead of falling back to live.
        self._move_start_report_pending = False
        self._position_update_task: asyncio.Task[None] | None = None
        self._target_position: int | None = None
        # True for the whole async_open_cover()/async_close_cover() body,
        # including any suspension inside _async_cancel_position_tracking()
        # or control_blind_with_retry(). _apply_decoded_event() checks this
        # alongside _has_live_position_tracking() because tracking itself
        # only starts once control_blind_with_retry() actually succeeds, so
        # a set_cover_position() leg's own live target can otherwise look
        # like stale leftover state while its write is still queued.
        self._command_in_flight = False
        self._position_update_source = "not recorded"
        self._position_source_kind = "startup default"
        self._position_confirmed_since_restart = False
        self._full_travel_resync_direction: str | None = None
        # Wall-clock time of the last motor position report actually
        # applied (see _handle_motor_position()) - exposed via
        # extra_state_attributes for dashboards/automations, alongside
        # self._position_source_kind, which separately carries its own
        # richer, multi-valued history (covering calibration, manual sync,
        # restored state, etc.) used by diagnostics.py and the Developer
        # Tools page. Only
        # ever set on a genuine, guard-passing update, never on a report
        # _handle_motor_position() ignores or treats as a redundant
        # duplicate - see that method's own docstring for why updating it
        # unconditionally would reintroduce the very "duplicate dashboard
        # timestamp" regression this feature was built to avoid.
        self._motor_report_time: str | None = None
        # This blind's last REALLY confirmed direction ("opening"/
        # "closing"), set only by _apply_decoded_event()'s STARTED_MOVING
        # branch (a reliably decoded echo, from either the primary
        # identity or, once _resolve_status_command() in api.py decodes
        # it, a secondary one) and async_open_cover()/async_close_cover()
        # (a Home Assistant command) - never by _handle_secondary_
        # activity()'s own fallback toggle guess, so a guess can never
        # become the basis for a later guess. Deliberately in-memory
        # only, never persisted to this subentry's own config: None again
        # after every Home Assistant restart, on purpose - see
        # _handle_secondary_activity()'s own comment for why a fresh run
        # must start with nothing to toggle from rather than trust a
        # direction nothing has re-confirmed since.
        self._last_confirmed_direction: str | None = None
        # True only while the live tracking task's current direction is
        # _handle_secondary_activity()'s own unconfirmed toggle guess, not
        # yet taken over by a real echo. Read by _async_position_update_
        # loop()'s own full-travel-reached branch and _apply_decoded_
        # event()'s own EVENT_STOPPED branch, both of which must never
        # treat a guessed direction's own outcome as durable, and by
        # _has_live_tracking_in_direction(), which must never let a live
        # guess be mistaken for the real, already-confirmed move its own
        # redundant-resend check exists for - see each one's own comment.
        self._position_tracking_is_guessed = False
        # monotonic() timestamp of the first stop attempt for the
        # *current* auto-stop-at-target episode, or None when none is in
        # flight. Reset to None on a CONFIRMED outcome; left untouched (and
        # retried next tick) on FAILED/UNCONFIRMED, up to
        # AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS - see that constant's own
        # comment in const.py. Also cleared whenever tracking itself is torn
        # down, and re-stamped fresh whenever self._pending_auto_stop_target
        # no longer matches self._target_position, so a timestamp from one
        # episode can never be silently inherited by a later, unrelated one.
        self._pending_auto_stop_since: float | None = None
        # The target self._pending_auto_stop_since above was stamped for.
        # None exactly when self._pending_auto_stop_since is.
        self._pending_auto_stop_target: int | None = None

    @property
    def available(self) -> bool:
        """Return whether the hub's serial connection is up."""
        return self._api.is_connected

    @property
    def icon(self) -> str:
        """Return an icon reflecting current movement direction or position."""
        if self._attr_is_opening:
            return "mdi:arrow-up-box"
        if self._attr_is_closing:
            return "mdi:arrow-down-box"
        if self._attr_is_closed:
            return "mdi:window-shutter"
        return "mdi:window-shutter-open"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the current position's source, visible without opening diagnostics.

        self._position_source_kind already drives diagnostics.py and the
        Developer Tools test-motor page (via self._record_position_update())
        with a richer, multi-valued history - "startup default", "restored
        HA state", "restored own backup", "calibration", "manual sync",
        "motor report", "primary status", "secondary identity activity",
        "HA command", "unconfirmed stop", and the two "unconfirmed -
        position update loop timed out"/"unconfirmed - backstop exhausted"
        values - so it is reused here as-is rather than introducing a
        second, narrower motor-vs-estimate flag that could drift out of
        sync with it.

        Translated the same way the Developer Tools page already
        translates this same value (config_flow.py's own
        "position_source" placeholder, sourced from this identical
        self._position_source_kind) - without this, a German/Spanish/
        French installation would see these internal English literals
        appear untranslated directly on the entity/dashboard for the
        first time, inconsistent with how the very same value already
        reads on that page. translate_phrase() falls back to the English
        literal for any value missing from its own phrase table, so an
        unrecognized or future value never disappears, just shows
        untranslated.

        self._motor_report_time is the wall-clock time of the last motor
        position report actually applied (None if none yet this session)
        - see _handle_motor_position()'s own docstring for why it is only
        ever updated on that method's genuine-update path, never on a
        report it ignores or treats as a duplicate.
        """
        return {
            "position_source": _translate_phrase(self.hass, self._position_source_kind),
            "motor_report_time": self._motor_report_time,
        }

    async def async_added_to_hass(self) -> None:
        """Restore the last known position and subscribe to update signals."""
        await super().async_added_to_hass()

        self._api.register_entity(
            self._status_device_id,
            self._status_enum,
            self._device_name,
            command_device_id=self._command_device_id,
            command_enum=self._command_enum,
            secondary_status_identities=self._secondary_status_identities,
        )

        restored_from_ha = False
        last_state = await self.async_get_last_state()
        if last_state:
            restored_position: int | None = None
            # ATTR_CURRENT_POSITION is the reported state attribute;
            # ATTR_POSITION is only the set_cover_position service field and is
            # never present on a restored state.
            raw_position = last_state.attributes.get(ATTR_CURRENT_POSITION)
            if isinstance(raw_position, (int, float)):
                restored_position = int(raw_position)
            elif raw_position is not None:
                try:
                    restored_position = int(str(raw_position))
                except ValueError:
                    restored_position = None

            if restored_position is None:
                if last_state.state == "open":
                    restored_position = 100
                elif last_state.state == "closed":
                    restored_position = 0

            if restored_position is not None:
                self._attr_current_cover_position = max(0, min(100, restored_position))
                self._attr_is_closed = self._attr_current_cover_position == 0
                restored_from_ha = True
                _LOGGER.debug(
                    "Restored position for %s (%s) to %d%% (raw=%s)",
                    self._device_name,
                    self._device_id,
                    self._attr_current_cover_position,
                    raw_position,
                )

        # Home Assistant's own restore_state had nothing for this entity -
        # fall back to this blind's own, independently-persisted backup
        # (see CONF_LAST_CONFIRMED_POSITION's own comment in const.py)
        # before falling all the way back to the calibration anchor below.
        # Exists because restore_state itself is not always reliable (a
        # brief, since-fixed Home Assistant Core regression; see
        # CHANGELOG.md's v1.6.0 entry for the corrected timeline) - this
        # backup does not depend on it.
        restored_from_own_backup = False
        if (
            not restored_from_ha
            and self._last_confirmed_position_from_config is not None
        ):
            self._attr_current_cover_position = (
                self._last_confirmed_position_from_config
            )
            self._attr_is_closed = self._attr_current_cover_position == 0
            restored_from_own_backup = True
            _LOGGER.debug(
                "No previous Home Assistant state for %s (%s); using this "
                "integration's own last confirmed position instead: %d%%",
                self._device_name,
                self._device_id,
                self._attr_current_cover_position,
            )

        # A calibration that just finished in this same "Pair and
        # calibrate" run is more trustworthy than any restored state,
        # including a seemingly-valid one (a reused blind_id could restore
        # a leftover position from an earlier, unrelated pairing episode).
        # CONF_INITIAL_POSITION (persisted by that same calibration step)
        # carries this across the hub reload that adding a subentry
        # triggers, but only counts as this override signal for a newly
        # registered blind - every other, already-established blind has its
        # own, possibly years-old CONF_INITIAL_POSITION that must not
        # override its real current restored position.
        fresh_calibration = False
        fresh_position = self._api.pop_fresh_calibration_position(self._blind_id)
        if fresh_position is None and self._is_newly_registered_entity:
            fresh_position = self._initial_position_from_calibration

        if fresh_position is not None:
            if restored_from_ha or restored_from_own_backup:
                _LOGGER.debug(
                    "Restored position for %s (%s) was %d%%, but this blind "
                    "was just calibrated in this same pairing - trusting "
                    "the freshly measured %d%% instead",
                    self._device_name,
                    self._device_id,
                    self._attr_current_cover_position,
                    fresh_position,
                )
            self._attr_current_cover_position = fresh_position
            self._attr_is_closed = fresh_position == 0
            restored_from_ha = False
            restored_from_own_backup = False
            fresh_calibration = True

        if self._attr_current_cover_position is None:
            if self._initial_position_from_calibration is not None:
                self._attr_current_cover_position = (
                    self._initial_position_from_calibration
                )
                self._attr_is_closed = self._attr_current_cover_position == 0
                _LOGGER.debug(
                    "No previous state for %s (%s); using the position "
                    "calibration actually ended at: %d%%",
                    self._device_name,
                    self._device_id,
                    self._attr_current_cover_position,
                )
            else:
                # Nothing to restore and not a freshly (re)calibrated blind
                # either: leave position/is_closed as the unknown None from
                # __init__ rather than asserting a specific but unverified 0%
                # (closed). Not a regression once the blind actually moves - the
                # same 0% anchor is still used then, just by async_open_cover()/
                # async_close_cover()/_apply_decoded_event() at the moment a
                # move starts, when a numeric baseline is actually needed.
                _LOGGER.debug(
                    "No previous state for %s (%s); leaving position "
                    "unknown until the next confirmed move",
                    self._device_name,
                    self._device_id,
                )

        if fresh_calibration:
            self._position_source_kind = "calibration"
            self._position_update_source = "fresh calibration result"
            startup_status = "measured during pairing / not confirmed since restart"
        elif restored_from_ha:
            self._position_source_kind = "restored HA state"
            self._position_update_source = "restored HA state"
            startup_status = "restored / estimated / not confirmed since restart"
        elif restored_from_own_backup:
            self._position_source_kind = "restored own backup"
            self._position_update_source = (
                "restored own backup (no Home Assistant restore_state)"
            )
            startup_status = "restored from own backup / not confirmed since restart"
        else:
            self._position_source_kind = "startup default"
            self._position_update_source = "startup default (no restored HA state)"
            startup_status = "estimated / not confirmed since restart"
        self._position_confirmed_since_restart = False
        self._full_travel_resync_direction = None

        self.async_write_ha_state()
        self._record_position_update(
            source=self._position_update_source,
            direction="idle",
            previous_position=None,
            new_position=self._attr_current_cover_position,
            status=startup_status,
        )

        if self._status_device_id is not None and self._status_enum is not None:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{SIGNAL_DEVICE_EVENT}_{self._status_device_id}_"
                    f"{self._status_enum}",
                    self._handle_event,
                )
            )
            # Keyed by device_id alone (no enum) to match how api.py's
            # _handle_message() dispatches it - a motor position report
            # carries no enum/channel of its own, unlike an "ss" status
            # frame. Not every device sends these (see
            # docs/motor-position.md); a device that never does simply
            # never triggers _handle_motor_position(), and the existing
            # time-based estimate stays in charge exactly as it always
            # has for every cover in this integration.
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{SIGNAL_MOTOR_POSITION}_{self._status_device_id}",
                    self._handle_motor_position,
                )
            )

        # One subscription per secondary identity (an additional physical
        # remote/wall-switch paired directly to the same motor, distinct
        # from whichever identity is trusted as primary) - routed to
        # _handle_secondary_activity(), not directly to _handle_event(),
        # so an identity whose command byte still doesn't decode keeps its
        # fallback toggle-guess behavior - see that method's own docstring.
        for secondary_device_id, secondary_enum in self._secondary_status_identities:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{SIGNAL_DEVICE_EVENT}_{secondary_device_id}_{secondary_enum}",
                    self._handle_secondary_activity,
                )
            )

        # One subscription per status identity this cover is registered
        # under (primary, plus each secondary above) for api.py's own
        # group-key dispatch (see SIGNAL_GROUP_DEVICE_EVENT's own comment
        # in const.py and _find_group_registrations() in api.py): a
        # remote's group key moves every motor taught to it with one RF
        # frame that carries that remote's shared sender device_id but a
        # different enum than any individual channel - this cover's own
        # real channel enum with its high nibble cleared. Routed to
        # exactly the same handler a direct, non-group frame on that same
        # identity would use: _handle_event() when the group-matched
        # identity is this cover's own primary one, _handle_secondary_
        # activity() when it is a secondary one. The motor really did
        # move (or stop) either way - a group key is still a real RF
        # command reaching this motor, just dispatched to several covers
        # at once instead of addressed to one - so a primary match earns
        # the same full position tracking a direct primary frame would
        # get. A secondary match goes through _handle_secondary_
        # activity() unchanged, which is *not* a uniformly more limited
        # path: a group-key press always carries a cleanly decodable up/
        # down/stop command, so it takes that method's own first branch -
        # the same full _apply_decoded_event() tracking a primary match
        # gets, just labeled "secondary identity activity" in diagnostics
        # - and only falls back to that method's cruder toggle-guess
        # heuristic for a frame whose command byte doesn't decode at all,
        # which a real group-key press never is. This supersedes an
        # earlier, more conservative design choice from an earlier
        # development pass that routed every group match through
        # _handle_secondary_activity() regardless of its primary/
        # secondary role - a deliberate change now, not a bug being
        # reverted.
        if self._status_device_id is not None and self._status_enum is not None:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{SIGNAL_GROUP_DEVICE_EVENT}_{self._status_device_id}_"
                    f"{self._status_enum}",
                    self._handle_event,
                )
            )
        for group_device_id, group_enum in self._secondary_status_identities:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass,
                    f"{SIGNAL_GROUP_DEVICE_EVENT}_{group_device_id}_{group_enum}",
                    self._handle_secondary_activity,
                )
            )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_MANUAL_POSITION_SYNC}_{self._command_device_id.upper()}_"
                f"{self._command_enum.upper()}",
                self._handle_manual_position_sync,
            )
        )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_STICK_STATUS_UPDATED,
                self._handle_status_update,
            )
        )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALIBRATION_COMPLETED,
                self._handle_calibration_completed,
            )
        )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_INVERT_DIRECTION_UPDATED,
                self._handle_invert_direction_updated,
            )
        )

        self.async_on_remove(
            self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_handle_hass_stop
            )
        )

    def _record_position_update(
        self,
        *,
        source: str,
        direction: str,
        previous_position: int | None,
        new_position: int | None,
        status: str,
        durable: bool = False,
    ) -> None:
        """Forward a position change to the API's diagnostic history log.

        Read back via api.get_last_position_update() by the Developer Tools
        page (config_flow.py) and diagnostics.py - a view separate from, and
        not automatically kept in sync with, the live
        self._attr_current_cover_position reported to Home Assistant
        itself. Every code path that changes the reported position calls
        this before returning; see each call site's own comment.

        Only the single most recent call per command identity survives
        (api.py's own _last_position_updates simply overwrites its dict
        entry each time), so previous_position does not uniformly mean
        "immediately before this exact call" - most call sites do mean
        that, but several (every site that reports a move's own natural
        or commanded conclusion - see self._last_known_move_start_
        position's own comment in __init__ for the mechanism and why)
        deliberately pass the position from where the whole move started
        instead, since that is the only version of "previous" still
        useful once every intermediate step along the way has already
        overwritten the one record a person can actually see. See each
        call site's own comment for which.

        durable=True additionally persists new_position as this blind's own
        CONF_LAST_CONFIRMED_POSITION backup (see that constant's own
        comment in const.py) - reserved for a genuinely RF/calibration-
        confirmed completion, never a plain elapsed-time estimate or a
        Developer Tools manual sync; see each call site's own comment.

        Also always emits a plain debug-log line, independent of (and
        never overwritten like) the single-slot diagnostics record above:
        api.get_last_position_update() only ever keeps the single most
        recent call, so the full sequence of position transitions behind
        one move - every estimate, a resync, a motor report, a stop-lead
        jump - is otherwise invisible once the next one overwrites it.
        This line is written on every call regardless, so that sequence
        is visible, in order, in Home Assistant's own debug log.
        """
        self._api.record_position_update(
            self._command_device_id,
            self._command_enum,
            source=source,
            direction=direction,
            previous_position=previous_position,
            new_position=new_position,
            position_source=self._position_source_kind,
            confirmed_since_restart=self._position_confirmed_since_restart,
            status=status,
        )
        _LOGGER.debug(
            "Device %s position %s -> %s (direction=%s source=%s status=%s)",
            self._device_name,
            "unknown" if previous_position is None else f"{previous_position}%",
            "unknown" if new_position is None else f"{new_position}%",
            direction,
            source,
            status,
        )
        if durable and new_position is not None:
            self._persist_last_confirmed_position(new_position)

    def _persist_last_confirmed_position(self, position: int) -> None:
        """Durably back up a genuinely confirmed position to this subentry.

        Called only from _record_position_update()'s own durable=True call
        sites. A no-op when the value has not actually changed (the common
        case - called on every confirmed stop) or when this entity was
        built without a config_entry_id/config_subentry_id, same as
        _async_position_update_loop()'s own background-task setup guards
        the missing config_entry_id case above.
        """
        if position == self._last_confirmed_position_from_config:
            return
        if self._config_entry_id is None or self._config_subentry_id is None:
            return
        config_entry = self.hass.config_entries.async_get_entry(self._config_entry_id)
        if config_entry is None:
            return
        subentry = config_entry.subentries.get(self._config_subentry_id)
        if subentry is None:
            return
        self._last_confirmed_position_from_config = position
        data = dict(subentry.data)
        data[CONF_LAST_CONFIRMED_POSITION] = position
        self.hass.config_entries.async_update_subentry(
            config_entry, subentry, data=data
        )

    @callback
    def _handle_status_update(self) -> None:
        """Refresh entity state when the hub's overall status changes."""
        self.async_write_ha_state()

    @callback
    def _handle_manual_position_sync(self, position: int) -> None:
        """Apply a position manually confirmed via Developer Tools."""
        normalized_position = max(0, min(100, int(position)))
        previous_position = self._attr_current_cover_position
        self._stop_position_tracking()
        self._attr_current_cover_position = normalized_position
        self._attr_is_closed = normalized_position == 0
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._move_start_time = None
        self._move_start_position = None
        # A manual sync redefines "where the cover is" outright, so any
        # move tracked before it is no longer relevant context for a
        # later diagnostic report - found in review: without this, a
        # stop or stray event after a manual sync could still show a
        # move from before the sync as "previous".
        self._last_known_move_start_position = None
        self._move_start_report_pending = False
        self._target_position = None
        self._position_tracking_is_guessed = False
        self._position_update_source = "Developer Tools manual position sync"
        self._position_source_kind = "manual sync"
        self._position_confirmed_since_restart = True
        self._full_travel_resync_direction = None
        self._record_position_update(
            source=self._position_update_source,
            direction="manual",
            previous_position=previous_position,
            new_position=normalized_position,
            status="confirmed/manual",
            # Deliberately not durable - see CONF_LAST_CONFIRMED_POSITION's
            # own comment in const.py.
            durable=False,
        )
        _LOGGER.warning(
            "Manual position sync applied cover=%s command_device_id=%s "
            "previous_position=%s new_position=%d status=confirmed/manual",
            self._device_name,
            self._command_device_id,
            previous_position,
            normalized_position,
        )
        self.async_write_ha_state()

    @callback
    def _handle_motor_position(self, motor_position: int, direction: str) -> None:
        """Apply a position reported by the motor while it stands still.

        Reports sent while the motor is moving ("01" opening, "02"
        closing) are ignored outright; the time-based estimate stays in
        charge until the motor reports itself stopped ("00"). The same
        guard also holds for as long as self._move_start_time is still
        set, not only while self._attr_is_opening/_is_closing happen to
        be True right now - a stray report that arrives in the narrow
        gap around a multi-step move's own internal phase changes (a
        resend, or set_cover_position's own open/close legs) must not be
        mistaken for that move's end and silently rewind the estimate the
        move itself is still relying on; doing so was observed to make
        some covers' own auto-stop-at-target logic stop early, since it
        would then be counting from a stale, pre-move baseline instead of
        the move actually in progress - see this feature's own CHANGELOG
        entry for both this and the next guard below.

        A report whose position exactly matches the last one already
        applied from a motor report (not merely the last estimate) is
        skipped entirely rather than triggering a second
        async_write_ha_state() - motors are observed to resend their own
        "sl" frame for the same resting position more than once (same
        general pattern as this protocol's documented command resends),
        and writing state again for genuinely the same confirmation
        creates a second, practically simultaneous dashboard/history
        entry for what is really one physical event. The first
        confirmation after a move is never skipped this way: at that
        point self._position_source_kind is still whatever the move
        itself set it to (never "motor report" yet), so the position
        source visibly changing from estimated to confirmed is still
        recorded, even on the rare move that already estimated the exact
        right resting position.

        The same skip also applies - even though self._position_source_
        kind is not yet "motor report" either - when a primary or
        secondary identity's own STOPPED already confirmed this exact
        move's conclusion (_apply_decoded_event()'s own matching fix, see
        its STOPPED branch's comment): a delayed "sl" frame arriving
        after that confirmation, reporting the same resting position, is
        the other half of the same real-world gap - a remote repeating
        its STOP frame covers the "two device confirmations" case there,
        this covers "a STOPPED echo followed by a delayed sl report" -
        and would otherwise clobber that already-correct diagnostics
        record with a content-free "previous == new" copy, exactly like
        the already-handled resent-"sl" case above. Narrowed to those two
        source kinds specifically (not "move concluded at all") so a
        first motor confirmation following the position-tracking loop's
        own conclusion - reaching a target or an endstop by elapsed time
        alone, or giving up as unconfirmed/backstop-exhausted, none of
        which are a device-level stop confirmation and so leave self.
        _position_source_kind unchanged - is still recorded even when it
        repeats the loop's own last value, same reasoning as the
        never-skipped first-confirmation case just above.

        self._motor_report_time (exposed via extra_state_attributes,
        alongside self._position_source_kind) is likewise only ever
        touched on this same genuine-update path, never on a report this
        method ignores or treats as a redundant duplicate - updating it
        unconditionally would bump the entity's visible state on every
        resend even when nothing else about the position changed,
        reintroducing the same duplicate-timestamp problem this method's
        other guards above already exist to avoid.
        """
        if direction != "00":
            return
        if (
            self._attr_is_opening
            or self._attr_is_closing
            or self._move_start_time is not None
        ):
            return
        new_position = 100 - max(0, min(100, int(motor_position)))
        previous_position = self._attr_current_cover_position
        # Second half of the condition mirrors _apply_decoded_event()'s own
        # STOPPED-branch fix (see its comment there): "primary status"/
        # "secondary identity activity" are the only two source kinds a
        # genuine device STOP confirmation ever sets (_handle_event()/
        # _handle_secondary_activity()), so this never fires for the
        # position-tracking loop's own conclusions (target/endstop reached,
        # backstop exhausted), which leave self._position_source_kind
        # untouched and must still be allowed to show their own first motor
        # confirmation - see the docstring above.
        move_conclusion_already_confirmed_by_device = (
            self._position_source_kind
            in ("primary status", "secondary identity activity")
            and self._last_known_move_start_position is not None
            and not self._move_start_report_pending
        )
        if previous_position == new_position and (
            self._position_source_kind == "motor report"
            or move_conclusion_already_confirmed_by_device
        ):
            return
        self._stop_position_tracking()
        self._attr_current_cover_position = new_position
        self._attr_is_closed = new_position == 0
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._move_start_time = None
        self._move_start_position = None
        self._target_position = None
        self._position_tracking_is_guessed = False
        self._position_update_source = "motor position report"
        self._position_source_kind = "motor report"
        self._position_confirmed_since_restart = True
        self._full_travel_resync_direction = None
        self._motor_report_time = dt_util.now().isoformat(timespec="seconds")
        # Reads self._last_known_move_start_position (where the move that
        # just concluded actually began), not the plain previous_position
        # above (the resting value already applied before this report,
        # used only for the resend-dedup check above): this report fires
        # specifically once tracking has already ended (see the guard
        # above), which is exactly the case where self._move_start_time/
        # _move_start_position - but not self._last_known_move_start_
        # position - have already been cleared, including by whichever
        # branch in _async_position_update_loop() ended the very move
        # this "sl" frame is now confirming. Without this, the motor's
        # own delayed confirmation would silently re-overwrite an
        # already-correct diagnostics record with "previous == new"
        # again. Guarded by self._move_start_report_pending (see its own
        # comment in __init__) so a SECOND, independent confirmation of
        # the same move - or a later, unrelated "sl" report with no
        # tracked move behind it at all - falls back to the plain,
        # current-equals-new value instead of repeating an ever-older
        # move's own start forever.
        if self._last_known_move_start_position is None or not (
            self._move_start_report_pending
        ):
            reported_previous_position = previous_position
        else:
            reported_previous_position = self._last_known_move_start_position
        self._move_start_report_pending = False
        self._record_position_update(
            source=self._position_update_source,
            direction="idle",
            previous_position=reported_previous_position,
            new_position=new_position,
            status="confirmed via sl frame",
            durable=False,
        )
        _LOGGER.info(
            "Motor position report applied cover=%s command_device_id=%s "
            "previous_position=%s new_position=%d status=confirmed via sl frame",
            self._device_name,
            self._command_device_id,
            previous_position,
            new_position,
        )
        self.async_write_ha_state()

    @callback
    def _handle_calibration_completed(
        self,
        device_id: str,
        device_enum: str,
        open_time: float,
        close_time: float,
        ending_position: int,
    ) -> None:
        """Apply newly measured travel times and calibration's end position.

        ending_position is whichever end stop the last-driven leg of the
        calibration (open or close - the person's own choice, see
        options_flow_calibration.py's calibration_initial_state step) reached.

        Matched against this entity's own full (device_id, device_enum)
        command identity, not self._device_id alone - SIGNAL_CALIBRATION_
        COMPLETED is hub-wide (see its own comment in const.py), and
        self._device_id is only unique when the subentry was paired after
        the composite unique_id fix; a bare device_id is shared across
        every channel of the same multi-channel remote. Found in review.
        """
        if device_id != self._command_device_id or device_enum != self._command_enum:
            return

        previous_position = self._attr_current_cover_position
        self._travel_time_open = open_time
        self._travel_time_close = close_time

        self._attr_current_cover_position = ending_position
        self._attr_is_closed = ending_position == 0
        self._position_update_source = "completed calibration"
        self._position_source_kind = "calibration"
        self._position_confirmed_since_restart = True
        self._full_travel_resync_direction = None
        # Calibration redefines the travel times and end position this
        # device's own moves are measured against, so a move tracked
        # under the old calibration is no longer relevant context for a
        # later diagnostic report - same reasoning as
        # _handle_manual_position_sync()'s own identical reset, found in
        # review there first.
        self._last_known_move_start_position = None
        self._move_start_report_pending = False
        self._record_position_update(
            source=self._position_update_source,
            direction="stop",
            previous_position=previous_position,
            new_position=ending_position,
            status="confirmed",
            durable=True,
        )

        _LOGGER.info(
            "Device %s calibration updated: open_time=%.2fs, close_time=%.2fs. "
            "Cover position set to %d%% (%s)",
            self._device_name,
            open_time,
            close_time,
            ending_position,
            "closed" if ending_position == 0 else "open",
        )

        self.async_write_ha_state()

    @callback
    def _handle_invert_direction_updated(
        self, subentry_id: str, invert_direction: bool
    ) -> None:
        """Apply a live CONF_INVERT_DIRECTION change without a hub reload.

        SIGNAL_INVERT_DIRECTION_UPDATED is hub-wide (fired once per
        `_on_entry_updated()` call, see that signal's own comment in
        const.py), so it is matched against this entity's own
        `_config_subentry_id` - the subentry_id payload lets this handler
        identify its own subentry directly, without re-deriving any
        device/command-identity fallback chain the way the primary/
        secondary RF-identity signals above must.

        `invert_direction` is not exposed via any state or
        extra_state_attributes value, only consulted internally by
        resolve_direction_command() the next time this cover actually
        moves, so no self.async_write_ha_state() call is needed here.
        """
        if subentry_id != self._config_subentry_id:
            return

        self._invert_direction = invert_direction
        _LOGGER.info(
            "Device %s invert_direction updated to %s",
            self._device_name,
            invert_direction,
        )

    async def _async_handle_hass_stop(self, _event: Event) -> None:
        """Freeze the current (estimated or motor-confirmed) position on HA shutdown."""
        await self._async_shutdown_position_tracking("Home Assistant stopping")

    async def _async_shutdown_position_tracking(self, reason: str) -> None:
        """Take a final position snapshot and cancel background tracking."""
        task = self._position_update_task
        if task is None:
            return

        previous_position = self._attr_current_cover_position
        self._update_position()
        if self.entity_id is not None:
            self.async_write_ha_state()
        _LOGGER.debug(
            "Stopping position tracking cover=%s reason=%s position=%s previous=%s",
            self._device_name,
            reason,
            self._attr_current_cover_position,
            previous_position,
        )
        await self._async_cancel_position_tracking(reason)

    async def _async_cancel_position_tracking(self, reason: str) -> None:
        """Cancel the background position-tracking task and await its exit."""
        # Ends whatever auto-stop-at-target episode the task being torn
        # down here was mid-retry on, unconditionally and before any early
        # return, so every caller gets this for free.
        self._pending_auto_stop_since = None
        self._pending_auto_stop_target = None
        task = self._position_update_task
        if task is None:
            return
        if task is asyncio.current_task():
            if self._position_update_task is task:
                self._position_update_task = None
            return

        if self._position_update_task is task:
            self._position_update_task = None
        if not task.done():
            task.cancel(reason)
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            _LOGGER.exception(
                "Position tracking task failed while stopping cover=%s reason=%s",
                self._device_name,
                reason,
            )

    async def async_will_remove_from_hass(self) -> None:
        """Clean up background tracking when the entity is removed."""
        # Ends this device's own in-flight move/retry loop immediately on
        # removal (the same mechanism async_stop_cover() uses), rather than
        # leaving it transmitting RF for a blind Home Assistant no longer
        # has an entity for. A no-op if nothing is in flight.
        self._api.cancel_pending_move(self._command_device_id, self._command_enum)
        await self._async_shutdown_position_tracking("entity removal or entry unload")
        await super().async_will_remove_from_hass()

    @callback
    def _handle_event(self, event: str) -> None:
        """Handle an activity event from the primary status identity."""
        _LOGGER.info(
            "Device %s (%s) received activity event: %s",
            self._device_name,
            self._device_id,
            event,
        )
        self._apply_decoded_event(
            event,
            source_kind="primary status",
            position_update_source=(
                f"primary status {self._status_device_id}/{self._status_enum} "
                f"command {event}"
            ),
        )

    def _apply_decoded_event(
        self, event: str, *, source_kind: str, position_update_source: str
    ) -> None:
        """Apply a reliably decoded move/stop event, from any identity source.

        Shared by _handle_event() (the primary status identity's own echo)
        and _handle_secondary_activity() (a secondary identity's frame,
        once _resolve_status_command() in api.py has decoded it) -
        source_kind/position_update_source only change how the result is
        labeled in diagnostics, never the logic itself. A STARTED_MOVING
        event repeating for a direction already reliably tracked is treated
        as a redundant resend rather than reapplied - see
        _has_live_tracking_in_direction()'s own docstring. One already
        tracked only as an unconfirmed guess (_handle_secondary_activity()'s
        own toggle fallback) is, similarly, treated as confirming that
        guess rather than starting over - see
        _has_live_guessed_tracking_in_direction()'s own docstring - keeping
        its original start position/time intact instead of rebasing them
        to this later confirmation.

        A STOPPED event that confirms a real, tracked move (not the
        never-actually-confirmed guess discarded to unknown just below)
        has its own diagnostics record report previous_position as where
        this move actually started (self._move_start_position), not the
        live estimate's own last intermediate tick - see that branch's own
        comment for why. Its direction, likewise, reports
        "opening"/"closing" - whichever this move was actually doing right
        up until this STOPPED landed - rather than the generic "stop",
        falling back to "stop" only when neither was actually set (a stray
        or redundant STOPPED with no move in progress to report on).

        A STOPPED confirming a move whose own conclusion was already shown
        once by another DEVICE confirmation - a remote resending its own
        STOP frame for as long as its button stays held, the primary
        identity's own echo arriving after a secondary identity already
        confirmed the same stop, or a delayed "sl" motor-position report
        arriving first - skips writing a new diagnostics record when
        nothing has moved since, rather than clobbering that still-accurate
        record with a content-free "previous == new" copy of itself - see
        that branch's own comment for why this is scoped differently from a
        repeated STARTED_MOVING above, which is always re-recorded
        regardless. Deliberately NOT skipped when the position-tracking
        loop's own elapsed-time estimate, with no device confirmation yet,
        concluded the move instead - found in review, this STOPPED is then
        this move's first genuine device confirmation and must still show
        its real start, even if it happens to repeat that loop conclusion's
        own last value exactly (see that branch's own comment for the full
        reasoning, and _handle_motor_position()'s own identical guard for
        the equivalent fix on that separate method).
        """
        if event in (EVENT_STARTED_MOVING_UP, EVENT_STARTED_MOVING_DOWN):
            physical_up = event == EVENT_STARTED_MOVING_UP
            logical_opening = physical_up != self._invert_direction
            # True for a repeat of a move already reliably confirmed and
            # tracked in this exact direction, not a new one - reported
            # directly from real-world use. Unlike the primary identity's
            # own status echo (reported once per move), a remote repeats
            # its own frame roughly every 0.1-0.15s for as long as its
            # button stays held, and this is the first branch
            # _handle_secondary_activity() takes as soon as
            # _resolve_status_command() (api.py) decodes a secondary
            # identity's command byte at all - unlike the toggle-guess
            # fallback below it, which has its own
            # self._has_live_position_tracking() early return to absorb
            # exactly this. Before this guard, every repeat re-ran the
            # rebase further below regardless, re-basing _move_start_time/
            # _move_start_position to "now" on every single one - and since
            # repeats like these arrive faster than real elapsed time can
            # accumulate past whatever int() truncates away in
            # _update_position(), the live estimate could get stuck near
            # its starting value for as long as the button stayed held
            # (observed directly: an 8-frame burst over ~0.9s stuck the
            # reported position at 84% for roughly 1.2s). Only the baseline
            # reset and the tracking restart are skipped below - narrower
            # than async_open_cover()'s/async_close_cover()'s own
            # is_redundant_resend gate, which also skips re-setting
            # self._last_confirmed_direction/self._position_tracking_is_
            # guessed there (harmless to repeat here regardless: this check
            # already requires both to already hold the same values it
            # would set them to again - see _has_live_tracking_in_
            # direction()'s own docstring). Labeling and the diagnostics
            # record still update unconditionally here, the same as those
            # two methods also still do for their own redundant resends - a
            # repeat is never trusted any less than a genuinely new
            # confirmation. (A second, narrower exception for the same two
            # skipped lines below - confirming a still-live guess in this
            # same direction, not overriding it - is covered separately by
            # is_confirming_live_guess just below.)
            is_redundant_repeat = self._has_live_tracking_in_direction(
                opening=logical_opening
            )
            # True when this same direction is currently tracked only as an
            # unconfirmed guess (_handle_secondary_activity()'s own toggle
            # fallback), and this reliably decoded echo is simply
            # confirming that guess rather than starting a new move -
            # found in review: letting the rebase below run anyway in this
            # case discarded however much distance the blind had actually
            # (really) travelled under the guess before this confirmation
            # arrived, the same "previous position" staleness
            # _apply_decoded_event()'s own STOPPED branch was fixed for,
            # just reached a different way. See
            # _has_live_guessed_tracking_in_direction()'s own docstring for
            # why this must stay a separate check from is_redundant_repeat
            # above, not merged into it.
            is_confirming_live_guess = self._has_live_guessed_tracking_in_direction(
                opening=logical_opening
            )
            genuinely_idle = (
                not self._has_live_position_tracking() and not self._command_in_flight
            )
            if genuinely_idle:
                # Neither a tracking task nor a command of ours is in flight, so
                # this can only be reporting a move started externally (remote,
                # wall switch, electric strap winder) rather than confirming one of
                # ours. Checked alongside self._command_in_flight, not
                # _has_live_position_tracking() alone, because a set_cover_position()
                # leg's own tracking does not start synchronously (see
                # self._command_in_flight's own comment in __init__) - using only
                # the tracking check would null out a genuinely in-flight target.
                # Once both are false, any leftover self._target_position is stale
                # and would otherwise silently cap this externally-started move at
                # an old percentage instead of the real full-travel endstop, exactly
                # like async_open_cover()/async_close_cover() already guard against
                # for a Home-Assistant-issued command starting the same way.
                self._target_position = None
            if self._attr_current_cover_position is None:
                # Mirrors async_open_cover()'s/async_close_cover()'s own guard for
                # a command starting from this same unknown state: a move is
                # actually starting now, so _update_position() needs a concrete
                # numeric baseline, unlike while idle where "unknown" can stand.
                self._attr_current_cover_position = 0
            # Explicitly int | None, matching the attribute's own declared
            # type - the EVENT_STOPPED branch below assigns this same local
            # without the guard above, so a narrower inferred type here would
            # wrongly reject that.
            previous_position: int | None = self._attr_current_cover_position
            _LOGGER.info(
                "Device %s physical_direction=%s logical_direction=%s",
                self._device_name,
                "up" if physical_up else "down",
                "opening" if logical_opening else "closing",
            )
            self._attr_is_opening = logical_opening
            self._attr_is_closing = not logical_opening
            # A real, decoded echo - whatever _handle_secondary_activity()'s
            # own toggle guess last set this to (if anything) is superseded
            # from here on, with zero special-casing needed on its part: see
            # that method's own docstring for how this takes over seamlessly.
            self._last_confirmed_direction = "opening" if logical_opening else "closing"
            self._position_tracking_is_guessed = False
            if not is_redundant_repeat and not is_confirming_live_guess:
                self._move_start_time = time.monotonic()
                self._move_start_position = self._attr_current_cover_position
                self._last_known_move_start_position = self._attr_current_cover_position
                self._move_start_report_pending = True
            self._position_source_kind = source_kind
            self._position_confirmed_since_restart = True
            self._full_travel_resync_direction = None
            self._position_update_source = position_update_source
            self._record_position_update(
                source=self._position_update_source,
                direction="opening" if logical_opening else "closing",
                previous_position=previous_position,
                new_position=self._attr_current_cover_position,
                status="confirmed",
            )
            if not is_redundant_repeat and not is_confirming_live_guess:
                self._start_position_tracking()
        elif event == EVENT_STOPPED:
            # First, before any other statement - same reasoning as
            # async_stop_cover()'s own identical first line. Ends this device's
            # own retry loop (if any) the instant a STOPPED echo lands, from
            # whatever source (HA-issued stop, auto-stop, or a physical
            # remote/electric strap winder press that never goes through this
            # integration's own command path), so a move's best-effort resend
            # cannot restart the motor right after a legitimate stop. A no-op
            # when nothing is in flight for this device/channel identity.
            #
            # Gated on not self._command_in_flight - unlike async_stop_
            # cover()'s own identical-looking first line, which must
            # always cancel unconditionally (that is a fresh stop request,
            # which has to reach a move still only queued for the lock,
            # same as it always did). This STOPPED echo, by contrast, is
            # only ever a late confirmation of an OLDER stop already
            # concluded - not a new stop request - so while a new command
            # for this same device is already in flight (still queued,
            # has not written yet), this echo cannot be confirming it and
            # must not cancel it either. Found in review (N2): without
            # this guard, such a stray-but-legitimate late echo (measured
            # 1.6-1.7s after its own stop in this integration's own real
            # logs - see the CHANGELOG) could cancel a brand new,
            # unrelated command that happened to still be queued when it
            # arrived, making it fail with "the command was not sent" for
            # no reason of its own.
            if not self._command_in_flight:
                self._api.cancel_pending_move(
                    self._command_device_id, self._command_enum
                )
            if self._position_tracking_is_guessed:
                # This move's direction was never actually confirmed by the
                # primary identity's own echo (see
                # _handle_secondary_activity()) - a real STOPPED just
                # arrived (reliably decoded regardless of source), but
                # nothing here can tell whether the guessed direction this
                # session tracked against was even right, so neither the
                # snap-to-endstop logic nor a durable write below it would
                # be justified. Falls back to unknown instead, the same as
                # every other never-confirmed ending in this module (see
                # the loop's own timeout/backstop branches below).
                previous_position = self._attr_current_cover_position
                self._stop_position_tracking()
                self._attr_current_cover_position = None
                self._attr_is_closed = None
                self._attr_is_opening = False
                self._attr_is_closing = False
                self._position_confirmed_since_restart = True
                self._full_travel_resync_direction = None
                self._move_start_time = None
                self._move_start_position = None
                self._target_position = None
                self._position_tracking_is_guessed = False
                # Consumes the flag like any other conclusion - else a
                # later, unrelated report would still show this move's
                # own stale start (found in review).
                self._move_start_report_pending = False
                self._record_position_update(
                    source=self._position_update_source,
                    direction="stop",
                    previous_position=previous_position,
                    new_position=None,
                    status="unconfirmed - direction toggled",
                )
                self.async_write_ha_state()
                return
            # Not simply self._attr_current_cover_position: diagnostics only
            # ever keeps the single most recent record per device (see
            # api.get_last_position_update()), and the live loop just below
            # (_update_position()) already overwrites that record on every
            # elapsed-time tick that crosses a new whole percent - so by the
            # time a STOPPED confirmation lands, the one entry a person can
            # actually see almost always already shows "previous == new",
            # even after a long, genuine move, because the live estimate had
            # already ticked its way to (very nearly) the final value before
            # this STOPPED echo ever arrived. Reported directly against a
            # real diagnostics screenshot: a move that had actually traveled
            # from 100% down to 83% still showed "Vorherige Position: 83%,
            # Neue Position: 83%" here. self._last_known_move_start_position -
            # set once, when this move actually began (the STARTED_MOVING
            # branch above, _handle_secondary_activity()'s own guessed-move
            # start, or async_open_cover()'s/async_close_cover()'s own
            # successful write for a Home-Assistant-issued move), and - unlike
            # self._move_start_position itself - never cleared again once
            # tracking for that move ends, only overwritten the next time a
            # move actually starts - makes that one visible entry span the
            # whole move instead. Falls back to the live position itself
            # (this branch's previous behavior) when no move was ever
            # tracked in the first place, e.g. a stray or redundant STOPPED
            # with nothing in progress - and also, per
            # self._move_start_report_pending (see its own comment in
            # __init__), when a still-earlier, device-CONFIRMED conclusion
            # (another STOPPED, a delayed "sl" report), or one of the
            # position loop's own unconfirmed/unknown-outcome branches
            # (loop timeout, backstop exhausted, a guessed direction
            # reaching an endstop unconfirmed), already consumed it for
            # this same move: a STOPPED echo that arrives once that has
            # already happened, found in review, is itself either a
            # redundant resend of an already-reported stop or a genuinely
            # stray one on an already-idle cover - neither should keep
            # re-showing that move's own start indefinitely. async_stop_
            # cover()'s own report and the position loop's own
            # target-reached branches deliberately do NOT consume the flag
            # (see its own comment in __init__), so they are not among the
            # "already reported" cases this falls back for - this STOPPED
            # echo, arriving after one of those, is exactly the case this
            # branch exists to still show the real start for.
            #
            # Captured before self._position_source_kind below is
            # overwritten: True exactly when a move WAS actually tracked
            # (self._last_known_move_start_position is not None - excludes
            # a stray/redundant STOPPED with nothing ever in progress,
            # which must still always record, same as before: see the "no
            # move was ever tracked" fallback just below) AND this same
            # move's own conclusion was already shown once BY ANOTHER
            # DEVICE CONFIRMATION - another STOPPED, or a delayed "sl"
            # report (self._position_source_kind still holding "primary
            # status"/"secondary identity activity"/"motor report" from
            # that earlier report, not yet this STOPPED's own source_kind).
            #
            # Deliberately NOT true when self._move_start_report_pending
            # was instead consumed by the position-tracking loop's own
            # conclusion (self._position_source_kind left at "time
            # estimate"/"unconfirmed - direction toggled"/"unconfirmed -
            # backstop exhausted"/"unconfirmed - position update loop timed
            # out", or anything else that isn't a device confirmation) -
            # fixed in review, found against the documented "Known
            # remaining gap" (2): a plain, un-commanded open/close reaching
            # its endstop by elapsed time alone, with no device
            # confirmation yet, followed later by this exact move's first
            # real device echo, must still show that real transition - the
            # loop's own estimate-only conclusion is not a redundant
            # device-level repeat of it, same reasoning
            # _handle_motor_position()'s own identical fix already gives
            # for its own equivalent guard.
            #
            # Used further down to skip re-recording a repeat that reports
            # no change, found in review against a real log: a remote
            # resending its own STOP frame roughly every 0.1-0.15s for as
            # long as its button stays held, or the primary identity's own
            # delayed echo of a stop the secondary identity already
            # confirmed, kept overwriting this move's correctly-reported
            # "100% -> 84%" with a content-free "84% -> 84%" from whichever
            # such repeat happened to land last.
            move_conclusion_already_confirmed_by_device = (
                self._position_source_kind
                in ("primary status", "secondary identity activity", "motor report")
                and self._last_known_move_start_position is not None
                and not self._move_start_report_pending
            )
            previous_position = (
                self._attr_current_cover_position
                if self._last_known_move_start_position is None
                or move_conclusion_already_confirmed_by_device
                else self._last_known_move_start_position
            )
            self._move_start_report_pending = False
            self._position_source_kind = source_kind
            self._position_confirmed_since_restart = True
            self._full_travel_resync_direction = None
            self._position_update_source = position_update_source
            self._stop_position_tracking()
            # Always re-estimate from elapsed time rather than snapping to
            # _target_position: by the time a self-requested stop's STOPPED echo
            # arrives, the target has already been reached and cleared, so a
            # STOPPED event that still finds a target set means the blind was
            # interrupted externally and the commanded target was never reached.
            self._update_position()
            # Tracks whether the branch below actually snapped to an exact
            # endstop (0/100), as opposed to leaving _update_position()'s raw
            # elapsed-time estimate in place - see its use on
            # _record_position_update()'s durable= argument below.
            position_snapped_to_endstop = False
            if self._attr_current_cover_position is not None:
                self._attr_current_cover_position = max(
                    0, min(100, self._attr_current_cover_position)
                )
                if self._target_position is None and (
                    (
                        self._attr_is_closing
                        and self._attr_current_cover_position
                        <= NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                    )
                    or (
                        self._attr_is_opening
                        and self._attr_current_cover_position
                        >= 100 - NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                    )
                ):
                    # An untargeted move - a remote/wall-switch/electric strap
                    # winder press, or Home Assistant's own open/close run to
                    # its natural end rather than a specific percentage -
                    # landing near an edge snaps to it as calibration drift,
                    # regardless of where it started. Neither source can mean
                    # "stop deliberately at this nearby percentage": that only
                    # exists via an actual target (set_cover_position(), or an
                    # explicit stop through async_stop_cover() - see its own
                    # docstring), and both leave self._target_position set or
                    # handle their own stop directly, so neither ever reaches
                    # here with it still None. Previously also required having
                    # *started* near the opposite edge, which left a strap
                    # winder's own button press short of the true endstop
                    # unless the move happened to span (almost) the full
                    # travel range - reported directly from real-world use: a
                    # press from 68% drove the motor to its physical end stop
                    # but the dashboard settled at 98%, not 100%.
                    self._attr_current_cover_position = (
                        0 if self._attr_is_closing else 100
                    )
                    position_snapped_to_endstop = True
                self._attr_is_closed = self._attr_current_cover_position == 0
            # Captured before the two flags below are cleared: reported
            # directly against a real diagnostics screenshot showing
            # "Richtung: Stopp" for an ordinary, single-direction stop - the
            # generic "stop" label said less than the blind had actually
            # just done. "stop" itself is kept as a fallback for the one
            # case where neither flag is set here in the first place: a
            # stray or redundant STOPPED with no move actually in progress,
            # where there genuinely is no direction to report.
            if self._attr_is_opening:
                executed_direction = "opening"
            elif self._attr_is_closing:
                executed_direction = "closing"
            else:
                executed_direction = "stop"
            self._attr_is_opening = False
            self._attr_is_closing = False
            # The log field is purely cosmetic (every real field - position
            # itself, and _record_position_update()'s new_position - was always
            # correct); it now reads the already-recalculated position instead
            # of a stale polling-tick snapshot.
            # self._attr_current_cover_position can legitimately be None here -
            # pre-calibration, or a late STOPPED confirming a device whose
            # auto-stop-at-target episode already gave up and reported unknown
            # (see AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS above). Guarded so
            # "%d%%" on None logs cleanly instead of a formatting error.
            _LOGGER.info(
                "Device %s STOPPED (position: %s)",
                self._device_name,
                "unknown"
                if self._attr_current_cover_position is None
                else f"{self._attr_current_cover_position}%",
            )
            # Skips only the single visible diagnostics record, never the
            # cleanup below it: a STOPPED confirming a move whose own
            # conclusion was already shown once BY ANOTHER DEVICE
            # CONFIRMATION, with nothing having moved since (both fields
            # comparing equal to what that earlier, already-correct record
            # already said), adds no information - writing it anyway would
            # only clobber that still-accurate record with a content-free
            # "previous == new" copy of itself. Scoped deliberately
            # narrowly: unlike a repeated STARTED_MOVING (see this method's
            # own docstring - always re-recorded, a repeat is never trusted
            # any less there), this move's own diagnostics record carries
            # something a MOVING repeat's own record does not - exactly
            # where the whole excursion began - which a later, no-op
            # repeat would otherwise erase for good. An unrelated, later
            # stop pressed on an already-idle cover still satisfies both
            # conditions (nothing to move, nothing new to report) and is
            # skipped the same way - accepted here as the same kind of
            # no-op this check exists to catch, not a second, separate
            # case to special-case apart from it.
            #
            # move_conclusion_already_confirmed_by_device (not just "was
            # consumed") is what keeps this from also swallowing the
            # genuinely different case fixed in review (gap (2) above): a
            # STOPPED arriving for the first time after only the position-
            # tracking loop's own elapsed-time conclusion (never a device
            # confirmation) must still be shown, even if it happens to
            # repeat that loop conclusion's own last value exactly -
            # previous_position's own ternary above already made sure that
            # record shows the move's real start rather than a copy of the
            # live position for this same reason.
            redundant_stop_confirmation = (
                move_conclusion_already_confirmed_by_device
                and previous_position == self._attr_current_cover_position
            )
            if not redundant_stop_confirmation:
                self._record_position_update(
                    source=self._position_update_source,
                    direction=executed_direction,
                    previous_position=previous_position,
                    new_position=self._attr_current_cover_position,
                    status="confirmed",
                    # Only durable when the branch above actually snapped to an
                    # exact endstop - the far more common case (a mid-travel
                    # remote/wall-switch/electric strap winder stop) leaves
                    # self._attr_current_cover_position as _update_position()'s raw
                    # elapsed-time estimate, which must never become this blind's
                    # CONF_LAST_CONFIRMED_POSITION backup (see that constant's own
                    # comment in const.py) - caught in review before this shipped.
                    durable=position_snapped_to_endstop,
                )
            self._move_start_time = None
            self._move_start_position = None
            if not self._has_live_position_tracking() and not self._command_in_flight:
                # Gap in the "usually external interruption" reasoning above: a
                # set_cover_position() leg that reverses direction while a
                # different, superseded move is still live awaits
                # _async_cancel_position_tracking() - a real suspension point -
                # after already setting its own new self._target_position, so
                # _has_live_position_tracking() alone cannot tell this window apart
                # from genuine idle. If the superseded move's own STOPPED echo lands
                # in that window, it is only confirming the move being superseded,
                # not interrupting the new leg, so it must not null out the new
                # leg's own target. self._command_in_flight (set for the whole
                # async_open_cover()/async_close_cover() duration) tells the two
                # apart, the same as it does for STARTED_MOVING.
                self._target_position = None
        else:
            _LOGGER.debug(
                "Device %s received unknown event: %s", self._device_name, event
            )

        self.async_write_ha_state()

    @callback
    def _handle_secondary_activity(self, event: str) -> None:
        """React to a secondary identity's frame, decoded when possible.

        _resolve_status_command() (api.py) already tries to decode every
        frame's real command byte, including a secondary identity's; when
        that succeeds (event is a known move/stop value), this delegates
        to _apply_decoded_event() - the same confirmed-event handling a
        primary echo gets, including a held remote button's own repeated
        frames being recognized as a redundant resend rather than each one
        reapplied (see that method's own docstring). Only when decoding
        stays unresolved does this fall back to guessing: toggling
        self._last_confirmed_direction (never
        carried over a restart - see that attribute's own comment in
        __init__) and driving the same elapsed-time tracking loop a
        confirmed move uses, flagged self._position_tracking_is_guessed
        until a later primary echo, or a STOPPED, resolves it one way or
        the other (see _apply_decoded_event()'s STARTED_MOVING and
        STOPPED branches).
        """
        if event in (EVENT_STARTED_MOVING_UP, EVENT_STARTED_MOVING_DOWN, EVENT_STOPPED):
            self._apply_decoded_event(
                event,
                source_kind="secondary identity activity",
                position_update_source=(
                    f"secondary identity activity (reliably decoded) command {event}"
                ),
            )
            return
        if self._has_live_position_tracking() or self._command_in_flight:
            return
        if self._last_confirmed_direction is None:
            return
        if self._attr_current_cover_position is None:
            return
        guessed_opening = self._last_confirmed_direction == "closing"
        self._attr_is_opening = guessed_opening
        self._attr_is_closing = not guessed_opening
        # Untargeted, like any other externally-started move: the loop's
        # own plain open/close branches decide when this reaches a
        # natural endstop.
        self._target_position = None
        self._move_start_time = time.monotonic()
        self._move_start_position = self._attr_current_cover_position
        self._last_known_move_start_position = self._attr_current_cover_position
        self._move_start_report_pending = True
        self._position_source_kind = "secondary identity activity"
        self._position_confirmed_since_restart = True
        self._full_travel_resync_direction = None
        self._position_update_source = (
            "secondary identity activity (direction toggled, unconfirmed)"
        )
        self._position_tracking_is_guessed = True
        _LOGGER.info(
            "Device %s secondary identity activity: toggled direction to "
            "%s from last confirmed %s (position %d%%, real tracking "
            "started - to be corrected by the primary identity's own "
            "echo, or falling back to unknown if none arrives)",
            self._device_name,
            "opening" if guessed_opening else "closing",
            self._last_confirmed_direction,
            self._attr_current_cover_position,
        )
        self._record_position_update(
            source=self._position_update_source,
            direction="opening" if guessed_opening else "closing",
            previous_position=self._attr_current_cover_position,
            new_position=self._attr_current_cover_position,
            status="unconfirmed - direction toggled",
        )
        self._start_position_tracking()
        self.async_write_ha_state()

    def _has_live_position_tracking(self) -> bool:
        """Return whether the position-tracking task is already live.

        "Live" means actually still running, not merely sitting in the slot
        uncleared. Used by _start_position_tracking() to decide whether a
        (re)start is needed, and by _handle_event() alongside
        self._command_in_flight - not alone - since a Home Assistant
        command's own tracking only starts once its control_blind_with_retry()
        call succeeds, not from the moment it is called, so this can read
        False for a stretch while a set_cover_position() leg's target is
        already genuinely current.
        """
        task = self._position_update_task
        return task is not None and not task.done() and not task.cancelling()

    def _start_position_tracking(self) -> None:
        """Start the background loop that time-estimates position while moving.

        This covers only the in-between, while the motor is still moving;
        once it reports itself stopped, _handle_motor_position() applies
        that confirmed position directly and this loop's own estimate is
        superseded, not merged with it.
        """
        existing_task = self._position_update_task
        if self._has_live_position_tracking():
            return
        if self._position_update_task is existing_task:
            self._position_update_task = None

        task_name = f"{DOMAIN} position update {self._blind_id}"
        config_entry = (
            self.hass.config_entries.async_get_entry(self._config_entry_id)
            if self._config_entry_id is not None
            else None
        )
        if config_entry is not None:
            task = config_entry.async_create_background_task(
                self.hass,
                self._async_position_update_loop(),
                task_name,
            )
        else:
            task = self.hass.async_create_background_task(
                self._async_position_update_loop(), task_name
            )
        self._position_update_task = task

    def _stop_position_tracking(
        self, reason: str = "position tracking stopped"
    ) -> None:
        """Request cancellation of the position-tracking task without awaiting it."""
        # Same reasoning and fix as _async_cancel_position_tracking() just
        # above, for this method's own fire-and-forget cancellation path.
        self._pending_auto_stop_since = None
        self._pending_auto_stop_target = None
        task = self._position_update_task
        if task is not None and not task.done():
            task.cancel(reason)
        if self._position_update_task is task:
            self._position_update_task = None

    def _has_live_tracking_in_direction(self, *, opening: bool) -> bool:
        """Return whether a move already in progress is tracked in this direction.

        True only when the cover already reports moving the same way AND
        the background tracking loop is actually still running with a valid
        baseline AND that tracking is not still _handle_secondary_activity()'s
        own unconfirmed guess. Used by async_open_cover()/async_close_cover()
        to recognise a redundant re-send of an already-in-progress move (e.g.
        a script's own intentional double-send for RF reliability) and skip
        re-freezing/re-basing the position estimate for it, so the running
        estimate stays continuous across the re-send instead of losing
        whatever distance the blind travelled while re-establishing it.
        _apply_decoded_event() uses it the same way for a reliably decoded
        STARTED_MOVING event repeating faster than a genuinely new move
        could - a remote repeating its own frame for as long as its button
        stays held, reported directly from real-world use.

        The guessed exclusion matters because this same shape of state
        (is_opening/is_closing set, task alive, a valid baseline) is exactly
        what a guess also sets up - without it, a real Home Assistant
        command arriving in the same direction as an in-flight guess would
        be misread as "redundant" and skip the block that actually confirms
        self._last_confirmed_direction and clears self._position_tracking_
        is_guessed (found in review before this shipped: a same-direction
        set_cover_position() call could then arm self._target_position on
        the still-guessed session, reaching the loop's explicit-target
        branch - which has no guess guard of its own, unlike its two plain
        open/close-to-endstop siblings - and persist the guess's own
        unconfirmed outcome as durable). Returning False here instead makes
        async_open_cover()/async_close_cover() treat that arrival as a
        genuinely new command: the guess is torn down and a fresh,
        unguessed tracking session takes over, the same way a reliably
        decoded echo already takes a guess over in _apply_decoded_event().

        _has_live_guessed_tracking_in_direction() just below is this
        method's own mirror image, for the opposite case: a reliably
        decoded echo confirming, rather than overriding, an in-flight
        guess.
        """
        already_same_direction = (
            self._attr_is_opening if opening else self._attr_is_closing
        )
        task = self._position_update_task
        return bool(
            already_same_direction
            and task is not None
            and not task.done()
            and self._move_start_time is not None
            and self._move_start_position is not None
            and not self._position_tracking_is_guessed
        )

    def _has_live_guessed_tracking_in_direction(self, *, opening: bool) -> bool:
        """Return whether an unconfirmed guess is already tracking this direction.

        The mirror image of _has_live_tracking_in_direction() just above -
        the identical shape of check, but requires
        self._position_tracking_is_guessed instead of excluding it. Used by
        _apply_decoded_event()'s own STARTED_MOVING branch to recognise a
        reliably decoded echo that is simply confirming a move
        _handle_secondary_activity() already started as a guess, rather
        than a genuinely new move starting now: in that case
        self._move_start_time/self._move_start_position must be left
        exactly as the guess set them - wherever the blind actually was
        when the guess began - not rebased to this confirmation's own,
        later moment.

        Found in review: a guess later confirmed partway through its own
        move was losing however much distance the blind had already
        (really) travelled before the confirmation arrived, the same
        "previous position" staleness _apply_decoded_event()'s own STOPPED
        branch was fixed for - just reached a different way here: a
        confirmed guess's own eventual stop could still show almost no
        distance travelled, even though the blind had in fact been moving
        the whole time.

        Deliberately kept separate from _has_live_tracking_in_direction()
        above rather than merged into it: that method's own docstring
        explains why a real Home Assistant command arriving over an
        in-flight guess must still tear it down and rebase fresh (the
        command needs its own correct accounting, not an uncertain guess's
        estimate) - only a reliably decoded echo confirming the same
        physical move, handled here, gets to keep the guess's own
        baseline.
        """
        already_same_direction = (
            self._attr_is_opening if opening else self._attr_is_closing
        )
        task = self._position_update_task
        return bool(
            already_same_direction
            and task is not None
            and not task.done()
            and self._move_start_time is not None
            and self._move_start_position is not None
            and self._position_tracking_is_guessed
        )

    def _waiting_for_full_travel_resync(self, direction: str) -> bool:
        """Return whether a fresh full-travel confirmation is still pending."""
        if (
            self._full_travel_resync_direction != direction
            or self._move_start_time is None
        ):
            return False
        travel_time = (
            self._travel_time_open
            if direction == "opening"
            else self._travel_time_close
        )
        return time.monotonic() - self._move_start_time < travel_time

    def _confirm_full_travel_resync(self, direction: str, position: int) -> None:
        """Record that reaching a travel limit makes the position trustworthy.

        Called from _async_position_update_loop()'s two plain-open/close
        branches once they reach 0/100, and from its explicit-target branch
        when a set_cover_position(0)/(100) call reaches that same endstop.
        The two plain branches only ever reach this call for a direction
        that was really confirmed - each has its own guard, right before
        this call site, that intercepts a still-unconfirmed
        _handle_secondary_activity() guess and falls back to unknown
        instead (see self._position_tracking_is_guessed's own comment in
        __init__), so this method itself never has to re-check that.
        self._position_confirmed_since_restart is set unconditionally: a
        real, elapsed-time-tracked full transit is equally trustworthy
        either way. The resync-specific cleanup below (clearing
        self._full_travel_resync_direction and recording the "estimated
        from full travel" diagnostic) only fires for a genuinely matching,
        actively-pending resync - the set_cover_position(0)/(100) call site
        never arms that attribute in the first place (see
        async_open_cover()'s/async_close_cover()'s own ternary, gated on
        self._target_position is None), so it only ever gets the
        unconditional confirmed-flag behavior above.

        self._position_source_kind is set to "time estimate" right
        before that same diagnostic - a plain open_cover()/close_cover()
        reaching its own far end by elapsed time alone, with no fresh
        device echo or Home-Assistant command behind this specific
        confirmation - rather than left at whatever it was when the move
        started (typically "HA command"). Found in review: without this,
        the diagnostics "Quelle" field kept crediting the original command
        for a conclusion the position-tracking loop itself determined,
        arbitrarily long after that command was issued and regardless of
        what, if anything, actually confirmed the stop.
        """
        self._position_confirmed_since_restart = True
        if self._full_travel_resync_direction != direction:
            return
        # self._full_travel_resync_direction is only ever armed right as
        # this same move starts (see async_open_cover()'s/async_close_
        # cover()'s own ternary) and always consumed here on its very
        # first full-travel confirmation, so self._move_start_report_
        # pending is reliably still True at this point - the fallback
        # below exists only for symmetry with every other reporting site
        # (see self._move_start_report_pending's own comment in __init__).
        previous_position = (
            self._attr_current_cover_position
            if self._last_known_move_start_position is None
            or not self._move_start_report_pending
            else self._last_known_move_start_position
        )
        self._move_start_report_pending = False
        self._full_travel_resync_direction = None
        self._position_source_kind = "time estimate"
        self._record_position_update(
            source=self._position_update_source,
            direction=direction,
            previous_position=previous_position,
            new_position=position,
            status="estimated from full travel",
            # Despite the "estimated" label, a full-travel resync is a real
            # endstop confirmation (elapsed time matched a full open/close),
            # so it counts as confirmed for CONF_LAST_CONFIRMED_POSITION.
            durable=True,
        )

    async def _async_position_update_loop(self) -> None:
        """Poll and time-estimate position every 0.2s while the cover is moving.

        This loop only ever produces a time-based estimate; a motor
        position report, once one arrives, is applied separately by
        _handle_motor_position(), not through this loop.

        The auto-stop-at-target branch below sends its own control_blind_
        stop() once the elapsed-time estimate reaches an intermediate
        target, then re-checks self._target_position against the value
        captured just before that await once the write returns - without
        that re-check, a same-direction retarget landing during the await
        would have its brand new target wiped out by whichever stale
        cleanup runs next.

        The plain fallthrough tick at the bottom - nothing reached a
        target or endstop this time - writes Home Assistant state exactly
        when self._update_position() reports the position actually
        changed, not on a fixed tick count regardless: the previous fixed-
        schedule version (every 5th tick, ~1s) could sit on a stale,
        already-superseded value for most of a second after a real change,
        and just as often forced an identical rewrite when elapsed time
        had not yet accumulated a whole new percent at all - a real cost
        (an extra state_changed event, and whatever a person's own
        automation or history graph does with it) for literally nothing
        new to report. Found in review: tying the write directly to
        self._update_position()'s own already-computed answer, the same
        value its own diagnostics record is already gated on, is strictly
        better on both counts at once, not a tuning tradeoff between them.
        """
        position_task = asyncio.current_task()
        # Captured once, here, rather than re-based on any later retarget
        # - see POSITION_UPDATE_LOOP_TIMEOUT_SECONDS's own comment in
        # const.py for why this loop's total running time is what gets
        # bounded, not the time since whichever target is current right now.
        loop_start_time = time.monotonic()
        try:
            while True:
                await asyncio.sleep(0.2)

                position_changed = self._update_position()

                if (
                    time.monotonic() - loop_start_time
                    >= POSITION_UPDATE_LOOP_TIMEOUT_SECONDS
                ):
                    # Outer safety net - see POSITION_UPDATE_LOOP_TIMEOUT_SECONDS's own
                    # comment in const.py. Mirrors the AUTO_STOP_CONFIRMATION_BACKSTOP_
                    # SECONDS-exhausted cleanup further down, plus clearing
                    # self._full_travel_resync_direction too, since this one can fire
                    # from any state this loop was in.
                    _LOGGER.error(
                        "Device %s: position tracking still running after "
                        "%.0fs with no target ever reached - reporting "
                        "position as unknown rather than keep polling "
                        "indefinitely",
                        self._device_name,
                        POSITION_UPDATE_LOOP_TIMEOUT_SECONDS,
                    )
                    previous_position = self._attr_current_cover_position
                    self._attr_current_cover_position = None
                    self._attr_is_closed = None
                    self._attr_is_opening = False
                    self._attr_is_closing = False
                    self._move_start_time = None
                    self._move_start_position = None
                    self._target_position = None
                    self._pending_auto_stop_since = None
                    self._pending_auto_stop_target = None
                    self._full_travel_resync_direction = None
                    # Consumes the flag like any other conclusion (found in
                    # review).
                    self._move_start_report_pending = False
                    self._position_source_kind = (
                        "unconfirmed - position update loop timed out"
                    )
                    self._record_position_update(
                        source=self._position_update_source,
                        direction="stop",
                        previous_position=previous_position,
                        new_position=None,
                        status="unconfirmed - position update loop timed out",
                    )
                    self.async_write_ha_state()
                    return

                if self._target_position is not None:
                    # An intermediate target (unlike 0/100, see needs_stop_command
                    # below) is only reached because a stop command sent from here makes
                    # it so, and two real delays sit between "software decides to stop"
                    # and "motor actually stops at target": D_start (the motor doesn't
                    # start the instant the stick accepts the move's own write) and
                    # D_stop (the motor doesn't stop the instant the stop write is
                    # issued) - roughly STOP_COMMAND_LATENCY_SECONDS each (see its own
                    # comment in const.py). Worked through the actual arithmetic, these
                    # enter the needed lead with opposite sign: when uncontended
                    # (D_start == D_stop) they cancel completely, leaving only
                    # T_stamp - _move_start_time's own now-near-zero stamping delay - to
                    # compensate for, which is itself ~0. An uncontended intermediate
                    # stop therefore needs no lead at all.
                    needs_stop_command = self._target_position not in (0, 100)
                    stop_lead_percent = 0.0
                    if needs_stop_command:
                        travel_time_for_lead = max(
                            self._travel_time_open
                            if self._attr_is_opening
                            else self._travel_time_close,
                            0.1,
                        )
                        # Baseline is T_stamp alone (see the derivation above), now ~0:
                        # STOP_COMMAND_LATENCY_SECONDS alone cancels out of this
                        # baseline exactly when uncontended, since both its appearances
                        # are equal.
                        stop_latency_seconds = 0.0
                        # When the shared lock is held by another blind's own move or
                        # stop right now, this stop still has to wait out whatever that
                        # cycle has left - up to one more STOP_COMMAND_LATENCY_SECONDS
                        # added to D_stop alone, so the uncontended cancellation above
                        # no longer holds and this adds it back. Checked fresh every
                        # tick, so this only widens the lead on ticks where contention
                        # is actually observed.
                        if self._api.move_lock_busy:
                            stop_latency_seconds += STOP_COMMAND_LATENCY_SECONDS
                        # travel_time_for_lead's own floor above only keeps this
                        # division from raising; it has no matching ceiling. See
                        # MAX_STOP_LEAD_PERCENT's own comment in const.py for why an
                        # unbounded lead is not just a cosmetically large number: past
                        # 100 it makes position_reached satisfied immediately regardless
                        # of actual position.
                        stop_lead_percent = min(
                            (stop_latency_seconds / travel_time_for_lead) * 100,
                            MAX_STOP_LEAD_PERCENT,
                        )
                    position_reached = (
                        self._attr_is_opening
                        and self._attr_current_cover_position is not None
                        and self._attr_current_cover_position
                        >= self._target_position - stop_lead_percent
                    ) or (
                        self._attr_is_closing
                        and self._attr_current_cover_position is not None
                        and self._attr_current_cover_position
                        <= self._target_position + stop_lead_percent
                    )
                    if position_reached:
                        previous_position_at_target = self._attr_current_cover_position
                        # Default: no resync was pending. Only the
                        # needs_stop_command=False sub-branch below can flip this True,
                        # right before calling _confirm_full_travel_resync() - see its
                        # own comment there.
                        resync_was_pending = False
                        if (
                            needs_stop_command
                            and stop_lead_percent > 0
                            and previous_position_at_target != self._target_position
                        ):
                            # stop_lead_percent (see its own derivation above) made
                            # position_reached fire before the raw elapsed-time
                            # estimate actually got here - the jump right below
                            # skips every percent between the two. Logged here,
                            # purely so that gap is visible in the debug log
                            # instead of looking like missing ticks; this changes
                            # nothing about the lead itself or when the stop is
                            # sent - see this branch's own derivation above for
                            # that, untouched.
                            _LOGGER.debug(
                                "Device %s stop-lead jump %d%% -> %d%% (lead=%.1f%%) "
                                "- skipping the raw elapsed-time steps in between",
                                self._device_name,
                                previous_position_at_target,
                                self._target_position,
                                stop_lead_percent,
                            )
                        self._attr_current_cover_position = self._target_position
                        _LOGGER.info(
                            "Device %s reached target position (%d%%)",
                            self._device_name,
                            self._target_position,
                        )
                        if needs_stop_command:
                            # Snapshot the target this stop is actually for, taken
                            # before the await below - see the re-check just after that
                            # same await for why.
                            if (
                                self._pending_auto_stop_since is None
                                or self._pending_auto_stop_target
                                != self._target_position
                            ):
                                # Either the first attempt for this episode, or a stale
                                # timestamp left over from a different target's episode
                                # that ended without going through the usual clearing
                                # paths. Either way, start this episode's own clock now
                                # rather than inheriting another episode's already-spent
                                # budget.
                                self._pending_auto_stop_since = time.monotonic()
                                self._pending_auto_stop_target = self._target_position
                            target_when_stop_was_sent = self._target_position
                            # Functionally a stop, same as async_stop_cover()'s own
                            # manual one - cancel_pending_move() comes first because the
                            # move ending here may still have control_blind_with_retry()
                            # retrying it.
                            self._api.cancel_pending_move(
                                self._command_device_id, self._command_enum
                            )
                            # control_blind_stop() waits for this move's own open/close
                            # write to finish transmitting and is briefly serialized
                            # against other writes too - closes the same gap
                            # async_stop_cover() closes for a manual stop, for this
                            # automatic one. Adds no delay in the normal case (nothing
                            # left in flight by the time this is reached).
                            stop_outcome = await self._api.control_blind_stop(
                                self._command_enum,
                                device_id=self._command_device_id,
                                stop_resends=self._stop_resends,
                                stop_resend_delay=self._stop_resend_delay,
                            )
                            if stop_outcome is not StopOutcome.CONFIRMED:
                                # Neither FAILED nor UNCONFIRMED is safe to treat as a
                                # successful stop: the motor may still be moving and
                                # this loop's own ability to act once a real stop lands
                                # would already be torn down. Leave state untouched and
                                # retry next tick, up to
                                # AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS total (see
                                # that constant's own comment in const.py).
                                if (
                                    time.monotonic() - self._pending_auto_stop_since
                                    >= AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS
                                ):
                                    # Re-check rather than trust the pre-await snapshot:
                                    # a same-direction retarget landing during this
                                    # attempt's own await already pointed
                                    # self._target_position at its new value, and
                                    # falling through to the unconditional clear below
                                    # would wipe that still-live target out from under
                                    # it.
                                    if (
                                        self._target_position
                                        != target_when_stop_was_sent
                                    ):
                                        self._pending_auto_stop_since = None
                                        self._pending_auto_stop_target = None
                                        _LOGGER.debug(
                                            "Device %s: auto-stop backstop "
                                            "exhausted for target (%d%%), "
                                            "but a newer retarget already "
                                            "claimed this device in the "
                                            "meantime - leaving its state "
                                            "alone instead of overwriting "
                                            "it with this now-stale "
                                            "target's own backstop "
                                            "cleanup",
                                            self._device_name,
                                            target_when_stop_was_sent,
                                        )
                                        continue
                                    _LOGGER.error(
                                        "Device %s: auto-stop at target "
                                        "position (%d%%) still unconfirmed "
                                        "after %.0fs - reporting position "
                                        "as unknown rather than keep "
                                        "trusting a stale estimate",
                                        self._device_name,
                                        self._target_position,
                                        AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS,
                                    )
                                    previous_position = (
                                        self._attr_current_cover_position
                                    )
                                    self._attr_current_cover_position = None
                                    self._attr_is_closed = None
                                    self._attr_is_opening = False
                                    self._attr_is_closing = False
                                    self._move_start_time = None
                                    self._move_start_position = None
                                    self._target_position = None
                                    self._pending_auto_stop_since = None
                                    self._pending_auto_stop_target = None
                                    # Consumes the flag like any other
                                    # conclusion (found in review).
                                    self._move_start_report_pending = False
                                    self._position_source_kind = (
                                        "unconfirmed - backstop exhausted"
                                    )
                                    self._record_position_update(
                                        source=self._position_update_source,
                                        direction="stop",
                                        previous_position=previous_position,
                                        new_position=None,
                                        status="unconfirmed - backstop exhausted",
                                    )
                                    self.async_write_ha_state()
                                    return
                                _LOGGER.warning(
                                    "Device %s: auto-stop at target "
                                    "position (%d%%) %s - retrying",
                                    self._device_name,
                                    self._target_position,
                                    "failed to send"
                                    if stop_outcome is StopOutcome.FAILED
                                    else "sent but not yet confirmed",
                                )
                                continue
                            self._pending_auto_stop_since = None
                            self._pending_auto_stop_target = None
                            if self._target_position != target_when_stop_was_sent:
                                # A same-direction retarget landed while the await above
                                # was in flight and already pointed
                                # self._target_position at its own new value
                                # (is_redundant_resend's own piggyback path leaves this
                                # same task running to keep tracking it). Falling
                                # through to the unconditional clear below would wipe
                                # that still-live target out from under it and end this
                                # task with nothing left tracking or auto-stopping the
                                # new leg. The stop just sent above is harmless either
                                # way - the motor only ever sees a bare pulse, never a
                                # position - so simply continue instead.
                                continue
                        else:
                            # A plain open_cover()/close_cover() reaching 0/100 confirms
                            # this via _confirm_full_travel_resync() (see the
                            # target_position-is-None branch below); a
                            # set_cover_position(0)/(100) call reaching the same endstop
                            # through this branch needs the identical call since
                            # self._full_travel_resync_direction is never armed for this
                            # branch in the first place (see
                            # async_open_cover()'s/async_close_cover()'s own ternary,
                            # gated on self._target_position is None).
                            #
                            # resync_was_pending is captured before this call, which
                            # clears self._full_travel_resync_direction the instant it
                            # matches, so the record_position_update() call in this
                            # branch's own common tail below can tell whether
                            # _confirm_full_travel_resync() already recorded this
                            # transition itself and skip a duplicate record.
                            resync_was_pending = self._full_travel_resync_direction == (
                                "closing" if self._attr_is_closing else "opening"
                            )
                            self._confirm_full_travel_resync(
                                "closing" if self._attr_is_closing else "opening",
                                self._target_position,
                            )
                        # Reaching a target here is a stop in every sense that matters
                        # to the entity's own reported state, whether a real stop
                        # command went out above or the motor's own end-stop did the job
                        # via the else branch - must clear is_opening/is_closing exactly
                        # like async_stop_cover() and the plain-open/close branch below
                        # do.
                        self._attr_is_opening = False
                        self._attr_is_closing = False
                        self._move_start_time = None
                        self._move_start_position = None
                        self._target_position = None
                        if not resync_was_pending:
                            # Refreshes the diagnostics/"Entwicklerwerkzeuge" (Home
                            # Assistant's Developer Tools) page's own
                            # last-position-update record
                            # (api.get_last_position_update()), separate from the live
                            # position reported above, for a set_cover_position() call
                            # reaching its intermediate target. Skipped on a
                            # freshly-armed resync (see resync_was_pending above):
                            # _confirm_full_travel_resync() already recorded that same
                            # transition itself, just above.
                            #
                            # previous_position reads self._last_known_move_start_
                            # position (where this move actually began), not
                            # previous_position_at_target (the live estimate's own
                            # last tick before snapping onto the target). This
                            # branch runs for either sub-branch above: needs_stop_
                            # command=True, which just sent its own real
                            # control_blind_stop(), or needs_stop_command=False (a
                            # set_cover_position(0)/(100) call reaching that same
                            # endstop naturally - corrected in review, this is NOT
                            # only the own-stop case). self._move_start_report_
                            # pending is deliberately left untouched (not consumed)
                            # here either way, so a later STOPPED echo for the same
                            # stop can still re-confirm the same start instead of
                            # falling back to live (see async_stop_cover()'s own
                            # identical fix and its docstring) - but for the
                            # needs_stop_command=False sub-branch specifically,
                            # _confirm_full_travel_resync() above never consumes it
                            # either (self._full_travel_resync_direction is never
                            # armed for a set_cover_position(0)/(100) call - see
                            # that method's own docstring), so if no later echo
                            # ever arrives for a motor without one, the flag stays
                            # True until the next move actually starts - a known,
                            # accepted gap (see CHANGELOG.md), not fixed here.
                            reported_previous_position = (
                                self._last_known_move_start_position
                                if self._last_known_move_start_position is not None
                                else previous_position_at_target
                            )
                            # Labels this record's own source as the loop's
                            # elapsed-time tracking, not whatever started the
                            # move (typically "HA command") - found in
                            # review: self._position_source_kind was left
                            # stale here, so the diagnostics "Quelle" field
                            # kept showing the original command for a
                            # conclusion the tracking loop itself determined,
                            # arbitrarily long after that command was issued.
                            self._position_source_kind = "time estimate"
                            self._record_position_update(
                                source=self._position_update_source,
                                direction="stop",
                                previous_position=reported_previous_position,
                                new_position=self._attr_current_cover_position,
                                status="confirmed",
                                durable=True,
                            )
                        self.async_write_ha_state()
                        return

                if self._target_position is None:
                    if (
                        self._attr_is_closing
                        and self._attr_current_cover_position is not None
                        and self._attr_current_cover_position <= 0
                        and not self._waiting_for_full_travel_resync("closing")
                    ):
                        if self._position_tracking_is_guessed:
                            # Reached what elapsed time implies is the far
                            # end without ever being confirmed by the
                            # primary identity's own echo (see
                            # _handle_secondary_activity()) - trusting this
                            # as a real endstop confirmation would risk
                            # writing a wrong position durably if the
                            # guessed direction was itself wrong. Falls
                            # back to unknown, the same as every other
                            # never-confirmed ending in this module.
                            previous_position_at_endstop = (
                                self._attr_current_cover_position
                            )
                            self._attr_current_cover_position = None
                            self._attr_is_closed = None
                            self._attr_is_opening = False
                            self._attr_is_closing = False
                            self._move_start_time = None
                            self._move_start_position = None
                            self._position_tracking_is_guessed = False
                            # Consumes the flag like any other conclusion
                            # (found in review).
                            self._move_start_report_pending = False
                            # Mirrors the status string as the kind, same
                            # convention as "unconfirmed - backstop
                            # exhausted"/"unconfirmed - position update loop
                            # timed out" elsewhere in this loop - was
                            # missing here (found in review), so the
                            # diagnostics "Quelle" field kept showing
                            # whatever started the move instead of naming
                            # this guess-never-confirmed conclusion.
                            self._position_source_kind = (
                                "unconfirmed - direction toggled"
                            )
                            self._record_position_update(
                                source=self._position_update_source,
                                direction="stop",
                                previous_position=previous_position_at_endstop,
                                new_position=None,
                                status="unconfirmed - direction toggled",
                            )
                            self.async_write_ha_state()
                            return
                        _LOGGER.info(
                            "Device %s reached fully closed position (0%%)",
                            self._device_name,
                        )
                        previous_position_at_endstop = self._attr_current_cover_position
                        self._attr_current_cover_position = 0
                        # Captured before the call below, which clears
                        # self._full_travel_resync_direction the instant it matches
                        # "closing" - lets the record_position_update() call further
                        # down know whether _confirm_full_travel_resync() already
                        # recorded this transition itself, to avoid a duplicate record.
                        resync_was_pending = (
                            self._full_travel_resync_direction == "closing"
                        )
                        self._confirm_full_travel_resync("closing", 0)
                        self._attr_is_opening = False
                        self._attr_is_closing = False
                        self._move_start_time = None
                        self._move_start_position = None
                        if not resync_was_pending:
                            # Same gap as the intermediate-target branch above, reached
                            # via the plain full-travel-to-endstop path instead. Skipped
                            # on a freshly-armed resync: _confirm_full_travel_resync()
                            # already recorded that same transition itself, just above.
                            # previous_position reads self._last_known_move_start_
                            # position (where this move actually began) rather than
                            # previous_position_at_endstop (the live elapsed-time
                            # estimate, already clamped to 0 by self._update_position()
                            # earlier this same tick) for the identical reason given at
                            # the intermediate-target branch above - guarded by
                            # self._move_start_report_pending the same way too (see
                            # that attribute's own comment in __init__).
                            reported_previous_position = (
                                previous_position_at_endstop
                                if self._last_known_move_start_position is None
                                or not self._move_start_report_pending
                                else self._last_known_move_start_position
                            )
                            self._move_start_report_pending = False
                            # Same staleness gap as the intermediate-target
                            # branch above, found in review there first: the
                            # loop's own elapsed-time conclusion must not be
                            # credited to whatever started the move.
                            self._position_source_kind = "time estimate"
                            self._record_position_update(
                                source=self._position_update_source,
                                direction="closing",
                                previous_position=reported_previous_position,
                                new_position=self._attr_current_cover_position,
                                status="confirmed",
                                durable=True,
                            )
                        self.async_write_ha_state()
                        return
                    if (
                        self._attr_is_opening
                        and self._attr_current_cover_position is not None
                        and self._attr_current_cover_position >= 100
                        and not self._waiting_for_full_travel_resync("opening")
                    ):
                        if self._position_tracking_is_guessed:
                            # Mirrors the closing->0 branch's own guard
                            # above - see its comment for why a guessed,
                            # never-confirmed direction must not be
                            # trusted as a real endstop confirmation.
                            previous_position_at_endstop = (
                                self._attr_current_cover_position
                            )
                            self._attr_current_cover_position = None
                            self._attr_is_closed = None
                            self._attr_is_opening = False
                            self._attr_is_closing = False
                            self._move_start_time = None
                            self._move_start_position = None
                            self._position_tracking_is_guessed = False
                            # Consumes the flag like any other conclusion
                            # (found in review).
                            self._move_start_report_pending = False
                            # Mirrors the closing->0 branch's own identical
                            # fix above (found in review there first).
                            self._position_source_kind = (
                                "unconfirmed - direction toggled"
                            )
                            self._record_position_update(
                                source=self._position_update_source,
                                direction="stop",
                                previous_position=previous_position_at_endstop,
                                new_position=None,
                                status="unconfirmed - direction toggled",
                            )
                            self.async_write_ha_state()
                            return
                        _LOGGER.info(
                            "Device %s reached fully open position (100%%)",
                            self._device_name,
                        )
                        previous_position_at_endstop = self._attr_current_cover_position
                        self._attr_current_cover_position = 100
                        # Captured before the call below, which clears
                        # self._full_travel_resync_direction the instant it matches
                        # "opening" - lets the record_position_update() call further
                        # down know whether _confirm_full_travel_resync() already
                        # recorded this transition itself, to avoid a duplicate record.
                        resync_was_pending = (
                            self._full_travel_resync_direction == "opening"
                        )
                        self._confirm_full_travel_resync("opening", 100)
                        self._attr_is_opening = False
                        self._attr_is_closing = False
                        self._move_start_time = None
                        self._move_start_position = None
                        if not resync_was_pending:
                            # Same gap as the intermediate-target branch above, reached
                            # via the plain full-travel-to-endstop path instead. Skipped
                            # on a freshly-armed resync: _confirm_full_travel_resync()
                            # already recorded that same transition itself, just above.
                            # previous_position reads self._last_known_move_start_
                            # position (where this move actually began) rather
                            # than previous_position_at_endstop (the live
                            # elapsed-time estimate, already clamped to 100 by
                            # self._update_position() earlier this same tick)
                            # for the identical reason given at the
                            # intermediate-target branch above - guarded by
                            # self._move_start_report_pending the same way too
                            # (see that attribute's own comment in __init__).
                            reported_previous_position = (
                                previous_position_at_endstop
                                if self._last_known_move_start_position is None
                                or not self._move_start_report_pending
                                else self._last_known_move_start_position
                            )
                            self._move_start_report_pending = False
                            # Mirrors the closing->0 branch's own identical
                            # fix above (found in review there first).
                            self._position_source_kind = "time estimate"
                            self._record_position_update(
                                source=self._position_update_source,
                                direction="opening",
                                previous_position=reported_previous_position,
                                new_position=self._attr_current_cover_position,
                                status="confirmed",
                                durable=True,
                            )
                        self.async_write_ha_state()
                        return

                if position_changed:
                    self.async_write_ha_state()
        except asyncio.CancelledError:
            _LOGGER.debug(
                "Position tracking cancelled for device %s", self._device_name
            )
            raise
        finally:
            if self._position_update_task is position_task:
                self._position_update_task = None

    def _update_position(self, *, as_of: float | None = None) -> bool:
        """Recompute the time-estimated current position while the motor moves.

        This is the elapsed-time estimate only; it has no visibility into
        a motor position report, which only ever arrives once the motor
        has stopped (see _handle_motor_position()) and is applied there
        directly, bypassing this method entirely.

        as_of overrides what "now" means for this one call, as a
        time.monotonic()-comparable value; every caller but one omits it
        and gets the real current time as before. async_stop_cover() is
        the one caller that passes an earlier timestamp deliberately, to
        keep control_blind_stop()'s own best-effort resend delay - which
        runs after the stop already took effect - from being counted as
        travel time; see that method's own docstring for how it derives
        the value - found in review.

        Returns whether self._attr_current_cover_position actually changed
        as a result of this call (always False on either early return
        below, since neither one touches it). Read by
        _async_position_update_loop()'s own fallthrough tick - see that
        loop's own comment for why it writes Home Assistant state exactly
        when this is True rather than on a fixed schedule regardless of
        whether anything is actually new to report. Every other caller
        (_async_shutdown_position_tracking(), _apply_decoded_event()'s own
        STOPPED branch, async_stop_cover()) already writes state right
        after its own call here regardless of this return value - the
        latter two unconditionally, and _async_shutdown_position_tracking()
        behind its own, pre-existing self.entity_id is not None guard,
        unrelated to this return value - so it is harmlessly ignored in
        all three.
        """
        if self._move_start_time is None or self._move_start_position is None:
            return False

        # Never negative: nothing in production pushes self._move_start_time
        # into the future (see STOP_COMMAND_LATENCY_SECONDS's own comment in
        # const.py), or as_of before it either - async_stop_cover() already
        # clamps that. Stays as a defensive guard regardless.
        elapsed_time = max(
            0.0,
            (as_of if as_of is not None else time.monotonic()) - self._move_start_time,
        )
        # Guard against a zero/negative travel time (corrupt or hand-edited
        # config data): dividing by it would raise ZeroDivisionError inside
        # this background task and silently freeze position tracking.
        travel_time = max(
            self._travel_time_open
            if self._attr_is_opening
            else self._travel_time_close,
            0.1,
        )

        total_position_change = (elapsed_time / travel_time) * 100

        if self._attr_is_opening:
            new_pos = self._move_start_position + total_position_change
            # An intermediate set_cover_position() target has no real
            # endstop to confirm against - just this estimate and the
            # loop's own explicit stop command. Capping here keeps the
            # estimate (and the "estimated" record it triggers below)
            # from counting past the target while that stop is still
            # being confirmed/resent.
            if self._target_position is not None:
                new_pos = min(new_pos, self._target_position)
        elif self._attr_is_closing:
            new_pos = self._move_start_position - total_position_change
            # Mirrors the opening branch's own cap above.
            if self._target_position is not None:
                new_pos = max(new_pos, self._target_position)
        else:
            return False

        previous_position = self._attr_current_cover_position
        self._attr_current_cover_position = max(0, min(100, int(new_pos)))
        self._attr_is_closed = self._attr_current_cover_position == 0
        position_changed = self._attr_current_cover_position != previous_position
        if position_changed:
            self._record_position_update(
                source=self._position_update_source,
                direction="opening" if self._attr_is_opening else "closing",
                previous_position=previous_position,
                new_position=self._attr_current_cover_position,
                status="estimated",
            )

        _LOGGER.debug(
            "Device %s position updated to %d%% (elapsed: %.2fs, travel_time: %.2fs)",
            self._device_id,
            self._attr_current_cover_position,
            elapsed_time,
            travel_time,
        )
        return position_changed

    async def async_open_cover(
        self, *, _preserve_target: bool = False, **kwargs: Any
    ) -> None:
        """Open the cover, or drive it upward as a leg of set_cover_position."""
        self._command_in_flight = True
        try:
            await self._async_open_cover_body(_preserve_target=_preserve_target)
        finally:
            self._command_in_flight = False

    async def _async_open_cover_body(self, *, _preserve_target: bool = False) -> None:
        """The actual work of async_open_cover(), wrapped by its own
        self._command_in_flight bookkeeping - see that method and
        self._command_in_flight's own comment in __init__ for why this
        needs to cover the method's *entire* body, every exit path
        included, not just its first await.

        cancel_pending_move() runs first, unconditionally, the same as
        async_stop_cover()'s own identical first line - needed here now
        too since control_blind_stop()'s own best-effort extra resends run
        detached in the background after a stop already returns (see that
        method's own docstring in api.py): without this, one of those
        stale resends could still land after this new move has already
        started and silently re-stop it.
        """
        self._api.cancel_pending_move(self._command_device_id, self._command_enum)
        if not _preserve_target:
            # A plain open request always means "go all the way to 100" -
            # clear any stale target left over from an earlier partial move.
            self._target_position = None
        action = resolve_direction_command("open", self._invert_direction)
        _LOGGER.debug(
            "Opening cover %s (command_id=%s enum=%s action=%s)",
            self._device_name,
            self._command_device_id,
            self._command_enum,
            action,
        )
        # A redundant re-send of an already-in-progress open must still
        # reach the stick again below, but must not re-freeze/re-base
        # position tracking - the blind never stopped moving between the two
        # sends. See _has_live_tracking_in_direction()'s own docstring.
        is_redundant_resend = self._has_live_tracking_in_direction(opening=True)
        if not is_redundant_resend:
            # A genuinely new move (first move ever, or a reversal) is
            # about to take over - snapshot whatever position the
            # *previous* move's own tracking still implies first, using
            # its own (about to be overwritten) direction flags and start
            # fields, a no-op if nothing was tracked. Then clear those
            # start fields so a stop landing on THIS call while it is
            # still only queued for the lock (self._move_start_time below
            # is only set once the write actually succeeds) reads the
            # live position just computed instead of the previous,
            # already-superseded move's own stale start - found in
            # review, the reversal case the existing async_stop_cover()
            # condition (self._move_start_time is not None) was meant to
            # catch but could not, since that old move's own start was
            # still in place and looked like this call's own.
            self._update_position()
            self._move_start_time = None
            self._move_start_position = None
        self._attr_is_opening = True
        self._attr_is_closing = False
        if self._attr_current_cover_position is None:
            self._attr_current_cover_position = 0
        self._position_update_source = "Home Assistant open command"
        self._position_source_kind = "HA command"
        self._full_travel_resync_direction = (
            "opening"
            if not self._position_confirmed_since_restart
            and self._target_position is None
            else None
        )
        self._record_position_update(
            source=self._position_update_source,
            direction="opening",
            previous_position=self._attr_current_cover_position,
            new_position=self._attr_current_cover_position,
            status="estimated",
        )
        if not is_redundant_resend:
            await self._async_cancel_position_tracking("new open command")
            # Reset here, unconditionally, rather than only in the
            # take-over block further down: that block only runs once the
            # write below actually succeeds, but this cancel already tore
            # down whatever was live - including a guess - regardless of
            # whether the write then succeeds or fails. Found in review:
            # leaving this for the take-over block alone meant a live
            # guess that lost the race against a failed write kept
            # self._position_tracking_is_guessed stuck at True with no
            # live task left to clear it - safe (no durable write ever
            # reads a stale True as true, since nothing here sets
            # durable=True with it still set), but it could later make an
            # unrelated, genuine EVENT_STOPPED discard a known position to
            # unknown for no reason.
            self._position_tracking_is_guessed = False
        self.async_write_ha_state()
        # Waits for any other transmission in flight, then retries until
        # the stick actually accepts the write rather than attempting once -
        # control_blind_with_retry() (api.py) serializes this hub-wide so
        # several blinds commanded together cannot all write in the same
        # window and have the stick silently drop all but one. Not applied
        # to async_stop_cover() - see its own docstring for why a manual
        # stop must stay instant and unretried instead.
        #
        # _move_start_time/tracking are deliberately not (re)started above
        # either for a genuinely new open - only once this call below
        # actually succeeds.
        try:
            sent = await self._api.control_blind_with_retry(
                self._command_enum,
                action,
                device_id=self._command_device_id,
                move_resends=self._move_resends,
                move_resend_delay=self._move_resend_delay,
            )
        except MoveCancelled:
            # Cancelled before it reached the stick - either a newer
            # command for this same cover (its own cancel_pending_move()
            # call at this method's own top superseded this one) or a
            # stop. Either way, whoever did the cancelling has already
            # left this entity in its own correct state - touching
            # anything here, including this call's own preserved target,
            # would only clobber that. Found in review (N1): the
            # previous, blanket "not sent" handling below cleared a
            # newer, still-live call's own target here when this one was
            # merely the one cancelled. Also raises no exception - this
            # is an intentional abort, not a failure (found in review,
            # N3/N7): e.g. "open then immediately stop" used to surface
            # as a HomeAssistantError here for no real failure.
            _LOGGER.debug(
                "Open command for device %s was cancelled before it "
                "reached the stick; leaving whatever superseded it alone",
                self._device_name,
            )
            return
        if not sent:
            # Re-check rather than trust the pre-await snapshot: a real status
            # frame can land while this write was in flight and already
            # stop-and-clear the original move's own tracking.
            if is_redundant_resend and self._has_live_tracking_in_direction(
                opening=True
            ):
                # The original move is still genuinely under way and its own
                # tracking is untouched - only this resend's own extra transmission
                # didn't get through. Leave the entity and the running move alone.
                _LOGGER.debug(
                    "Redundant open resend for device %s did not reach "
                    "the stick; the original move is unaffected",
                    self._device_name,
                )
                self.async_write_ha_state()
                return
            # The command never reached the stick - undo the optimistic
            # "opening" state so the entity doesn't report a movement that never
            # happened. Also drop any target this call was asked to preserve
            # (_preserve_target=True): with no move under way there is nothing
            # left for that target to describe, and leaving it stale let a
            # later, unrelated move read it back and get auto-stopped at a
            # long-invalid position.
            #
            # Gated on _preserve_target specifically, not unconditional: a plain
            # open never owns a target concept, but a different, still-live
            # set_cover_position() leg's own target can have landed in
            # self._target_position during this call's own await, and clearing
            # it unconditionally would clobber that other leg's legitimate
            # target for no reason of this call's own.
            self._attr_is_opening = False
            self._move_start_time = None
            self._move_start_position = None
            if _preserve_target:
                self._target_position = None
            # A reversal that tore down a previous move's own tracking
            # above (not is_redundant_resend) but then never actually sent
            # must not leave that previous move's own flag stuck True -
            # found in review (W1, the 6th leak site): a later, genuinely
            # unrelated DEVICE-confirmed report (a stray STOPPED echo, a
            # delayed "sl" frame - these read the flag directly, not
            # was_opening_before_stop/was_closing_before_stop, so clearing
            # both attr flags above does not already protect them) would
            # otherwise show that aborted move's own stale start. Consumes
            # it like any other unconfirmed conclusion.
            self._move_start_report_pending = False
            await self._async_cancel_position_tracking("open command failed")
            self.async_write_ha_state()
            reason = _translate_block_reason(
                self.hass, self._api.transmit_block_reason
            ) or _runtime_translation_text(self.hass, "command_not_sent")
            raise HomeAssistantError(
                _runtime_translation_text(
                    self.hass,
                    "cover_open_failed",
                    name=self._device_name,
                    reason=reason,
                )
            )

        # Only now that the stick has accepted the command do we know the
        # motor is genuinely about to start turning - starting the clock and
        # tracking loop earlier meant a set_cover_position() leg queued
        # behind other blinds could have its target evaluated against time
        # spent only waiting, not moving. Skipped for a redundant resend,
        # whose original tracking already reflects the wait.
        # Re-checked here too: if the original move was stopped-and-cleared
        # for real while this write was in flight, (re)start tracking as a
        # fresh move would rather than leave nothing tracking it.
        if not is_redundant_resend or not self._has_live_tracking_in_direction(
            opening=True
        ):
            self._attr_is_opening = True
            self._attr_is_closing = False
            self._last_confirmed_direction = "opening"
            self._position_tracking_is_guessed = False
            self._move_start_position = self._attr_current_cover_position
            self._last_known_move_start_position = self._attr_current_cover_position
            self._move_start_report_pending = True
            # Plain time.monotonic(), not pushed into the future - see
            # stop_lead_percent's own comment in _async_position_update_loop()
            # below for where that compensation lives instead and why: pushing
            # it here fixed an intermediate-target overshoot but froze the
            # reported position for just over a second at the start of every
            # move. Compensating on the stop side instead costs accuracy only on
            # an intermediate stop's own trigger instant, already compensated
            # for on purpose, rather than responsiveness on every move.
            self._move_start_time = time.monotonic()
            self._start_position_tracking()
        self.async_write_ha_state()

    async def async_close_cover(
        self, *, _preserve_target: bool = False, **kwargs: Any
    ) -> None:
        """Close the cover, or drive it downward as a leg of set_cover_position."""
        self._command_in_flight = True
        try:
            await self._async_close_cover_body(_preserve_target=_preserve_target)
        finally:
            self._command_in_flight = False

    async def _async_close_cover_body(self, *, _preserve_target: bool = False) -> None:
        """The actual work of async_close_cover() - see async_open_cover()'s
        own mirror of this split for why it exists, including its own
        cancel_pending_move() first line.
        """
        self._api.cancel_pending_move(self._command_device_id, self._command_enum)
        if not _preserve_target:
            # Same reasoning as async_open_cover: a plain close always targets
            # 0, so drop any stale partial-move target first.
            self._target_position = None
        action = resolve_direction_command("close", self._invert_direction)
        _LOGGER.debug(
            "Closing cover %s (command_id=%s enum=%s action=%s)",
            self._device_name,
            self._command_device_id,
            self._command_enum,
            action,
        )
        # A redundant re-send of an already-in-progress close must still
        # reach the stick again below, but must not re-freeze/re-base
        # position tracking - the blind never stopped moving between the two
        # sends. See _has_live_tracking_in_direction()'s own docstring.
        is_redundant_resend = self._has_live_tracking_in_direction(opening=False)
        if not is_redundant_resend:
            # See async_open_cover()'s own mirror of this point for why.
            self._update_position()
            self._move_start_time = None
            self._move_start_position = None
        self._attr_is_opening = False
        self._attr_is_closing = True
        if self._attr_current_cover_position is None:
            self._attr_current_cover_position = 0
        self._position_update_source = "Home Assistant close command"
        self._position_source_kind = "HA command"
        self._full_travel_resync_direction = (
            "closing"
            if not self._position_confirmed_since_restart
            and self._target_position is None
            else None
        )
        self._record_position_update(
            source=self._position_update_source,
            direction="closing",
            previous_position=self._attr_current_cover_position,
            new_position=self._attr_current_cover_position,
            status="estimated",
        )
        if not is_redundant_resend:
            await self._async_cancel_position_tracking("new close command")
            # See async_open_cover()'s own mirror of this point for why
            # this reset belongs here, unconditionally, rather than only
            # in the take-over block further down.
            self._position_tracking_is_guessed = False
        self.async_write_ha_state()
        # Same retry-until-accepted write, same reasoning, as
        # async_open_cover() above. Also the same: tracking is deliberately
        # not (re)started above for a genuinely new close either.
        try:
            sent = await self._api.control_blind_with_retry(
                self._command_enum,
                action,
                device_id=self._command_device_id,
                move_resends=self._move_resends,
                move_resend_delay=self._move_resend_delay,
            )
        except MoveCancelled:
            # See async_open_cover()'s own mirror of this point (N1/N3/N7)
            # for why.
            _LOGGER.debug(
                "Close command for device %s was cancelled before it "
                "reached the stick; leaving whatever superseded it alone",
                self._device_name,
            )
            return
        if not sent:
            # Re-check rather than trust the pre-await snapshot: a real status
            # frame can land while this write was in flight and already
            # stop-and-clear the original move's own tracking.
            if is_redundant_resend and self._has_live_tracking_in_direction(
                opening=False
            ):
                # The original move is still genuinely under way and its own
                # tracking is untouched - only this resend's own extra transmission
                # didn't get through. Leave the entity and the running move alone.
                _LOGGER.debug(
                    "Redundant close resend for device %s did not reach "
                    "the stick; the original move is unaffected",
                    self._device_name,
                )
                self.async_write_ha_state()
                return
            # The command never reached the stick - undo the optimistic
            # "closing" state. Also drop any preserved target, gated on
            # _preserve_target - see async_open_cover()'s mirror of this point
            # for the full reasoning.
            self._attr_is_closing = False
            self._move_start_time = None
            self._move_start_position = None
            if _preserve_target:
                self._target_position = None
            # See async_open_cover()'s own mirror of this point (W1, the
            # 6th leak site) for why.
            self._move_start_report_pending = False
            await self._async_cancel_position_tracking("close command failed")
            self.async_write_ha_state()
            reason = _translate_block_reason(
                self.hass, self._api.transmit_block_reason
            ) or _runtime_translation_text(self.hass, "command_not_sent")
            raise HomeAssistantError(
                _runtime_translation_text(
                    self.hass,
                    "cover_close_failed",
                    name=self._device_name,
                    reason=reason,
                )
            )

        # Same reasoning as async_open_cover()'s own mirror of this point:
        # only start the clock and tracking loop once the stick has actually
        # accepted the command. Skipped for a redundant resend, whose
        # original tracking already reflects the wait.
        # Re-checked here too: if the original move was stopped-and-cleared
        # for real while this write was in flight, (re)start tracking rather
        # than leave nothing tracking it.
        if not is_redundant_resend or not self._has_live_tracking_in_direction(
            opening=False
        ):
            self._attr_is_opening = False
            self._attr_is_closing = True
            self._last_confirmed_direction = "closing"
            self._position_tracking_is_guessed = False
            self._move_start_position = self._attr_current_cover_position
            self._last_known_move_start_position = self._attr_current_cover_position
            self._move_start_report_pending = True
            # Plain time.monotonic() - see async_open_cover()'s own mirror of
            # this point for why.
            self._move_start_time = time.monotonic()
            self._start_position_tracking()
        self.async_write_ha_state()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover, freezing the current (estimated or motor-confirmed) position.

        Sent via control_blind_stop(), which falls back to a plain
        control_blind() write if its own brief serialization cannot be had
        quickly (see that method's own docstring in api.py).
        cancel_pending_move() runs first, unconditionally, so a stop
        actively ends any retry loop still running for this blind rather
        than merely not starting a new one.

        Position tracking is deliberately left running - and the position
        is not frozen - until control_blind_stop() actually returns: freezing
        up front made the estimate stop advancing while the real write could
        still be queued behind another blind's transmission under
        contention, several points away from where the blind had actually
        gotten to.

        self._target_position is cleared up front regardless: the
        background tracking loop's own auto-stop-at-target branch triggers
        only while a target is set, and must not fire its own, second
        control_blind_stop() for this blind while this one is still in
        flight.

        control_blind_stop() returns a StopOutcome (see its own docstring in
        api.py). FAILED is handled exactly as a bare False always was.
        UNCONFIRMED means a write went out but nothing confirms the stick -
        let alone the motor - ever received it; this method does not retry
        further on it (unlike the auto-stop-at-target loop) since a manual
        stop press must stay responsive rather than wait on a confirmation
        that may never come - only the confidence behind the reported
        estimate changes, reflected in _position_source_kind below.

        was_opening_before_stop/was_closing_before_stop, and the fallback
        branch's own re-check against them further down, exist because
        control_blind_stop() above is a genuine suspension point during
        which a different, newer async_open_cover()/async_close_cover() call
        can start for this same device and claim it before this call
        resumes - the matching re-checks below (for self._target_position,
        for StopOutcome.FAILED's own restore, and in the general fallback)
        all guard against clobbering that newer call's own live state.

        previous_position/the direction recorded to diagnostics further
        below mirror _apply_decoded_event()'s own STOPPED branch fix, for
        the identical reason: previous_position reads
        self._last_known_move_start_position (where this move actually
        began), not the live estimate's own last tick, and the direction reports
        whichever way the blind was actually moving right up until this
        stop landed - read from was_opening_before_stop/
        was_closing_before_stop above, since self._attr_is_opening/
        self._attr_is_closing are already cleared by the time the
        diagnostics call below is reached - falling back to "stop" only
        when neither was actually true (a stop pressed on an already-
        stationary cover, with no move in progress to report a direction
        for). Found in review: this method runs for a stop Home Assistant
        itself issues (its own Stop button, a script or automation calling
        cover.stop_cover), a different trigger from _apply_decoded_event()'s
        own STOPPED branch, which only runs for a hardware-echo-confirmed
        stop - so the same previous-position/direction fix had to be
        applied here separately; neither branch calls the other.

        This report is optimistic - sent before any motor echo for this
        same stop can arrive - so, unlike a genuine device-confirmed
        conclusion, it deliberately does NOT consume self._move_start_
        report_pending (see that attribute's own comment in __init__):
        reading it also requires self._move_start_time is not None, since
        was_opening_before_stop/was_closing_before_stop alone can be True
        even with no move ever actually started yet - a newer open/close
        call sets those optimistically before its own write, so a stop
        landing while that write is still queued would otherwise show an
        older, already-concluded move's own start (found in review, W1).
        This condition alone was not enough for a direction *reversal*
        specifically, found in a later review (A1): there, the previous
        move had not concluded at all, only been superseded, so self._
        move_start_time still belonged to it and looked exactly like a
        genuinely started new move - closed on the async_open_cover()/
        async_close_cover() side instead (see their own docstrings),
        which now clears both start fields the moment a reversal's own
        early setup runs, before this method could ever see them.

        executed_direction further below is gated by this same self._
        move_start_time is not None check now too - found missing in yet
        another review round: it used to read was_opening_before_stop/
        was_closing_before_stop unconditionally, so a stop landing on a
        queued-but-unstarted call reported "opening"/"closing" to
        diagnostics even though previous_position here already correctly
        showed no real move had happened.

        Likewise mirrored, in part: whether this stop's own diagnostics
        record counts as durable enough to refresh CONF_LAST_CONFIRMED_
        POSITION. An untargeted, CONFIRMED stop landing within NEAR_END_
        STOP_SNAP_TOLERANCE_PERCENT of an edge, having also started within
        that same tolerance of the opposite edge, snaps to the exact
        endstop and is recorded durable - a Home-Assistant-issued stop can
        land at a true endstop too, not only a hardware-echo-confirmed one.

        This method deliberately keeps *both* conditions - landed near an
        edge *and* started near the opposite one - even though
        _apply_decoded_event()'s own STOPPED branch has since dropped the
        second one (see NEAR_END_STOP_SNAP_TOLERANCE_PERCENT's own comment
        in const.py for why that branch could safely relax it): that
        branch only ever runs for an untargeted move, which this
        integration's own open/close commands always are too, so nothing
        reaching it ever represents a deliberately chosen *arbitrary*
        near-edge position. A stop Home Assistant itself issues is
        different - the whole point of a manual Stop press, a script, or an
        automation calling cover.stop_cover is to land wherever it was
        asked to, including deliberately a few percent short of an edge -
        so dropping the opposite-edge-start requirement here too would
        silently override exactly that choice. Keeping it means this
        method still only snaps a stop that looks like a genuine full-range
        traversal, not any stop that merely happens to land close to 0/100.

        Requiring CONFIRMED in addition is this method's own extra
        condition, with nothing equivalent in the branch it otherwise
        mirrors: that branch only ever runs once a STOPPED event has
        actually arrived, which is itself the confirmation, while this
        method actively sends the stop and can genuinely not know whether
        it landed at all when the outcome comes back UNCONFIRMED - found
        in review, since without it a write nothing confirms the stick (let
        alone the motor) ever received could still snap and durably persist
        purely because the pure elapsed-time estimate happened to land near
        an edge. Every other stop - the far more common mid-travel case,
        and any stop at all when not CONFIRMED - keeps _update_position()'s
        raw elapsed-time estimate and is never durable, exactly as before.

        Position tracking being left running throughout, as described
        above, still means the final estimate below is as of whenever
        control_blind_stop() happens to return. stop_acked_at_out corrects
        for that: it receives the exact accept moment from
        control_blind_stop() (see that parameter's own paragraph there for
        why the list needs no guarding against another call's own
        timestamp), and, only when confirmed, the position below is
        computed as of that moment plus the usual STOP_COMMAND_LATENCY_
        SECONDS motor-reaction allowance, clamped to never read later than
        right now. Every other case keeps reading the position as of right
        now, exactly as before this fix - found in review.

        control_blind_stop() itself used to return only once its own
        best-effort extra resends were done, however long after the
        primary accept that took - so even with the as_of correction just
        above giving the *final* estimate the right answer, position
        tracking's own live 0.2s ticks in between kept visibly advancing
        the dashboard for that whole extra stretch, since nothing had told
        them a stop was already confirmed. Reported directly from
        real-world use: the blind stopped immediately, but the dashboard
        kept counting down for another second or two before (invisibly)
        correcting itself. control_blind_stop() now returns right after
        the primary accept instead, its own resends detached into the
        background from there (see that method's own docstring in api.py)
        - closing the gap this correction was papering over rather than
        only compensating for it after the fact.
        """
        # First, before any other statement: ends this device's own move
        # retry loop now so it cannot resend the open/close command after
        # the stop below has already gone out.
        self._api.cancel_pending_move(self._command_device_id, self._command_enum)
        _LOGGER.debug(
            "Stopping cover %s (command_id=%s enum=%s)",
            self._device_name,
            self._command_device_id,
            self._command_enum,
        )
        previous_target_position = self._target_position
        self._target_position = None
        # Snapshot of which direction (if any) this device was already
        # reporting, taken at this same pre-await point. The fallback branch
        # near the end of this method compares against this to recognise
        # when a different, newer async_open_cover()/async_close_cover() call
        # has already taken over this device while this call was suspended.
        was_opening_before_stop = self._attr_is_opening
        was_closing_before_stop = self._attr_is_closing
        stop_acked_at_out: list[float] = []
        stop_outcome = await self._api.control_blind_stop(
            self._command_enum,
            device_id=self._command_device_id,
            acked_at_out=stop_acked_at_out,
            stop_resends=self._stop_resends,
            stop_resend_delay=self._stop_resend_delay,
        )
        if stop_outcome is StopOutcome.FAILED:
            # The stop never reached the stick. Nothing else has been touched
            # yet, so tracking/is_opening/is_closing/_move_start_* need no
            # restore. The target is different: it was actively cleared above,
            # so it is re-checked (not unconditionally restored) against a
            # different, newer call that may have already claimed the target
            # slot for its own live move while this await was in flight.
            if self._target_position is None:
                self._target_position = previous_target_position
            else:
                _LOGGER.debug(
                    "Device %s: stop command failed to send, but a newer "
                    "move already claimed its own target in the meantime "
                    "- leaving it alone instead of restoring this now-"
                    "stale stop's own target",
                    self._device_name,
                )
            reason = _translate_block_reason(
                self.hass, self._api.transmit_block_reason
            ) or _runtime_translation_text(self.hass, "command_not_sent")
            raise HomeAssistantError(
                _runtime_translation_text(
                    self.hass,
                    "cover_stop_failed",
                    name=self._device_name,
                    reason=reason,
                )
            )

        if (
            self._attr_is_opening != was_opening_before_stop
            or self._attr_is_closing != was_closing_before_stop
        ):
            # A different, newer async_open_cover()/async_close_cover() call
            # already started for this same device while this call was
            # suspended inside control_blind_stop() above, and has already set
            # up (or torn down) its own state. Falling through to the cleanup
            # below regardless would cancel tracking and publish a position for
            # whichever move is current now, not the one this call was actually
            # trying to stop - read as the position "jumping" on a quick
            # reversal. Nothing left for this call to do.
            _LOGGER.debug(
                "Device %s: a newer move already started for this device "
                "while this stop command was still in flight - leaving "
                "its state alone instead of overwriting it with this "
                "now-stale stop's own fallback cleanup",
                self._device_name,
            )
            return

        # Only now, with a write actually done, is it safe to stop the
        # background tracking loop and read its estimate.
        #
        # Not simply self._attr_current_cover_position: diagnostics only
        # ever keeps the single most recent record per device (see
        # api.get_last_position_update()), and the live loop just below
        # (_update_position(), called every 0.2s while moving) already
        # overwrites that record on every elapsed-time tick that crosses a
        # new whole percent - so by the time this stop's own write has
        # actually gone out, the one entry a person can see almost always
        # already shows "previous == new", even after a long, genuine
        # move. self._last_known_move_start_position - set once, when this
        # move actually began, and - unlike self._move_start_position
        # itself - never cleared again once that move concludes, only
        # overwritten by the next move's own start - makes that one
        # visible entry span the whole move instead. was_opening_before_
        # stop/was_closing_before_stop (not self._move_start_report_
        # pending) decide this, and the flag is deliberately left
        # untouched here: this call's own report is optimistic, sent
        # before the motor's own STOPPED echo (if any) arrives, so
        # consuming the flag here would make that later, more
        # authoritative echo fall back to the live position instead of
        # re-confirming the same move's start - found in review (the
        # normal case for an echo-capable motor). Falls back to the live
        # position when no move was actually in progress, e.g. a stop
        # pressed on an already-stationary cover.
        #
        # self._move_start_time is not None is also required, not just
        # was_opening_before_stop/was_closing_before_stop alone: a newer
        # async_open_cover()/async_close_cover() sets self._attr_is_
        # opening/is_closing optimistically before it ever writes (see
        # that method's own comment), so a stop landing while that write
        # is still queued behind another blind sees was_opening_before_
        # stop True despite no move having actually started yet - found
        # in review (W1). self._move_start_time is only ever set once a
        # write actually succeeds and stays None until then (or after a
        # prior move's own conclusion clears it), so this check tells
        # "optimistically marked opening" apart from "genuinely moving"
        # and falls back to the live position for the former instead of
        # showing a stale, already-concluded earlier move's own start.
        previous_position = (
            self._last_known_move_start_position
            if (was_opening_before_stop or was_closing_before_stop)
            and self._move_start_time is not None
            and self._last_known_move_start_position is not None
            else self._attr_current_cover_position
        )
        confirmed = stop_outcome is StopOutcome.CONFIRMED
        self._position_source_kind = "HA command" if confirmed else "unconfirmed stop"
        self._full_travel_resync_direction = None
        self._position_update_source = "Home Assistant stop command"
        # See this method's own docstring for the full reasoning.
        stop_position_as_of = None
        if confirmed and stop_acked_at_out:
            stop_position_as_of = min(
                stop_acked_at_out[0] + STOP_COMMAND_LATENCY_SECONDS,
                time.monotonic(),
            )
        # Deliberately not touched here either way: self._target_position
        # was already cleared to None at the top of this method. If it is
        # not None here, a different, newer async_set_cover_position() call's
        # own write already claimed this slot for its own live target -
        # clearing it here would be actively wrong, since that racing call's
        # own post-await re-check already re-arms tracking for it and needs
        # this same target intact to auto-stop at.
        if self._target_position is not None:
            _LOGGER.debug(
                "Device %s: stop fallback running with a newer target "
                "already claimed (%d%%) - leaving it for that call's own "
                "logic to resolve",
                self._device_name,
                self._target_position,
            )
        await self._async_cancel_position_tracking("Home Assistant stop command")
        self._update_position(as_of=stop_position_as_of)
        # Captured before the two flags below are cleared, from
        # was_opening_before_stop/was_closing_before_stop rather than
        # self._attr_is_opening/self._attr_is_closing directly: a different,
        # newer move claiming this device would already have returned above,
        # so these still agree at this point, but reading the two locals
        # already captured for that check keeps this independent of exactly
        # when the two attributes themselves get cleared just below. "stop"
        # alone said less than this cover had actually just been doing, for
        # the far more common case of a real move actually in progress right
        # up until this stop - see this method's own docstring. Kept as the
        # fallback for the one case where neither was actually true: a stop
        # pressed on an already-stationary cover, with nothing in progress
        # to report a direction for.
        #
        # Also requires self._move_start_time is not None, same as
        # previous_position's own gating just above and for the identical
        # reason (W1/A1): was_opening_before_stop/was_closing_before_stop
        # alone can be True with no real motor movement ever having
        # started, for a newer open/close call whose write was still only
        # queued when this stop landed. Found in a later review round:
        # previous_position already correctly fell back to the live
        # position for that case, but this direction was still reported as
        # "opening"/"closing" regardless - misleadingly implying a move had
        # actually happened. "stop" is the right label here too, matching
        # what previous_position's own fallback already implies.
        if was_opening_before_stop and self._move_start_time is not None:
            executed_direction = "opening"
        elif was_closing_before_stop and self._move_start_time is not None:
            executed_direction = "closing"
        else:
            executed_direction = "stop"
        # Deliberately keeps both the landed-near-an-edge check and the
        # started-near-the-opposite-edge one, unlike _apply_decoded_event()'s
        # own STOPPED branch, which has since dropped the second - see this
        # method's own docstring, and NEAR_END_STOP_SNAP_TOLERANCE_PERCENT's
        # own comment in const.py, for why a Home-Assistant-issued stop
        # keeps needing both: unlike an untargeted remote/wall-switch/strap-
        # winder press, a manual Stop/script/automation can genuinely mean
        # "stop deliberately a few percent short of this edge". Uses
        # was_closing_before_stop/was_opening_before_stop rather than
        # self._attr_is_closing/self._attr_is_opening for the same reason
        # executed_direction above does. The self._target_position check
        # excludes the one case where a racing async_set_cover_position()
        # call already claimed this slot for its own live target during
        # the control_blind_stop() await above (see the "Deliberately not
        # touched here either way" comment above) - that target's own
        # eventual arrival, not this stale stop, decides whether *that*
        # move ends at a real endstop. Read on _record_position_update()'s
        # own durable= argument below - found in review: without this, a
        # Home-Assistant-issued stop landing exactly at a true endstop
        # never refreshed CONF_LAST_CONFIRMED_POSITION, unlike the
        # identical hardware-echo-confirmed case this mirrors.
        #
        # Also requires confirmed (StopOutcome.CONFIRMED, captured above as
        # this same local): also found in review, as a second, independent
        # gap in the first version of this fix. An UNCONFIRMED outcome
        # means nothing here knows whether the stick - let alone the motor
        # - ever actually received this stop, so neither the snap nor a
        # durable write below it would be justified; the raw elapsed-time
        # estimate is exactly as uncertain near an edge as anywhere else in
        # that case. _apply_decoded_event()'s own STOPPED branch has no
        # equivalent check because it has no equivalent gap: it only ever
        # runs once a STOPPED event has actually arrived, which is itself
        # the confirmation, whereas this method actively sends the stop and
        # must consider the two kinds of confidence - was the write
        # accepted, and does the landing position look like a real endstop
        # - separately.
        position_snapped_to_endstop = False
        if (
            confirmed
            and self._attr_current_cover_position is not None
            and self._target_position is None
            and self._move_start_position is not None
            and (
                (
                    was_closing_before_stop
                    and self._attr_current_cover_position
                    <= NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                    and self._move_start_position
                    >= 100 - NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                )
                or (
                    was_opening_before_stop
                    and self._attr_current_cover_position
                    >= 100 - NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                    and self._move_start_position
                    <= NEAR_END_STOP_SNAP_TOLERANCE_PERCENT
                )
            )
        ):
            self._attr_current_cover_position = 0 if was_closing_before_stop else 100
            # _update_position() already set this once above for its own raw
            # estimate; redone here since the snap just above can have moved
            # the position again since then (see _apply_decoded_event()'s own
            # STOPPED branch for the identical follow-up reasoning).
            self._attr_is_closed = self._attr_current_cover_position == 0
            position_snapped_to_endstop = True
        self._attr_is_opening = False
        self._attr_is_closing = False
        self._move_start_time = None
        self._move_start_position = None
        self._position_tracking_is_guessed = False
        if not confirmed:
            # UNCONFIRMED: logged, not retried - staying responsive matters
            # more here than for the background auto-stop-at-target loop. The
            # estimate is reported exactly as it always was; only the confidence
            # behind it changes, reflected in _position_source_kind above.
            _LOGGER.warning(
                "Device %s: stop command sent but not confirmed accepted "
                "by the stick - position now estimated, not confirmed",
                self._device_name,
            )
        self._record_position_update(
            source=self._position_update_source,
            direction=executed_direction,
            previous_position=previous_position,
            new_position=self._attr_current_cover_position,
            status="estimated" if confirmed else "estimated/unconfirmed",
            # Only durable when the block above actually snapped to an
            # exact endstop - see this method's own docstring and that
            # block's own comment for the full reasoning.
            durable=position_snapped_to_endstop,
        )
        self.async_write_ha_state()

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the cover to a specific position by chaining open/close."""
        target_position = kwargs[ATTR_POSITION]
        # Tracked separately from the None->0 default just below: that
        # default exists only so the comparisons/logging further down have
        # a number to work with, never as a claim that the cover is
        # actually, confirmedly at 0. Without this, set_cover_position(0)
        # on a cover whose position was never yet confirmed (None) would
        # compare its defaulted 0 against a requested 0, read as "already
        # there", and return without ever sending a close command at all -
        # found in review.
        position_was_unknown = self._attr_current_cover_position is None
        if self._attr_current_cover_position is None:
            self._attr_current_cover_position = 0
        current_position = self._attr_current_cover_position

        _LOGGER.info(
            "Setting cover %s position from %d%% to %d%%",
            self._device_name,
            current_position,
            target_position,
        )

        if target_position == current_position and not position_was_unknown:
            if self._attr_is_opening or self._attr_is_closing:
                _LOGGER.debug(
                    "Target position equals current position while moving, "
                    "stopping instead of letting it continue past the target"
                )
                await self.async_stop_cover()
            else:
                _LOGGER.debug(
                    "Target position equals current position, no action needed"
                )
            return

        self._target_position = target_position

        if target_position > current_position:
            _LOGGER.info(
                "Moving cover %s UP to reach target %d%%",
                self._device_name,
                target_position,
            )
            await self.async_open_cover(_preserve_target=True)
        else:
            _LOGGER.info(
                "Moving cover %s DOWN to reach target %d%%",
                self._device_name,
                target_position,
            )
            await self.async_close_cover(_preserve_target=True)


class SchellenbergGroupCover(CoverEntity):
    """A group cover (GimpArm/schellenberg_usb#117): one entity that moves
    several already-paired shutters at once with a single RF command, via
    a shared (device_id, enum) channel taught directly to each member's
    own motor by SchellenbergGroupSubentryFlow's teach flow (config_flow.
    py) - this stick's own fixed hub_id (api.py's hub_id property) paired
    with a freshly reserved 0x01-0x0F enum (identities.reserve_group_
    enum()), taught to every member the same teach_60/finish_40 way an
    individual blind's own first pairing teaches its own enum (api.
    pair_device_and_wait()). **Redesigned in review**: an earlier version
    of this class used a device_id/enum *captured* by listening to a real
    remote's own group-key press - see SchellenbergGroupSubentryFlow's
    own class docstring for why that could never actually have moved a
    real, stick-paired motor. This shared channel is unrelated to, but
    shaped exactly like, a Schellenberg remote's own physical "group key"
    - see api.py's _find_group_registrations() for that separate, passive
    recognition feature, which reacts only to a REAL remote's own
    group-key frame, never to anything this entity itself sends (see
    below for why).

    Deliberately much simpler than SchellenbergCover: no calibration, no
    travel-time tracking, and - unlike every other cover in this
    integration - no independently tracked position of its own, and no
    way to ever acquire one either: _handle_message() (api.py) is only
    ever invoked from incoming serial data, with no loopback path from
    this entity's own writes (see below for which api.py calls these
    make) back into it, so sending a command through this entity can
    never itself be recognized as an incoming frame by
    _find_group_registrations() or anything else that
    updates a member's tracked position. Inventing a precise percentage
    here, with no real position source behind it, would be dishonest -
    instead this reports only the coarse, optimistic open/closed/unknown
    state implied by whichever command was last actually sent, via Home
    Assistant's own ATTR_ASSUMED_STATE convention for exactly this kind of
    fire-and-forget actuator.

    **Fixed, traced from a real installation's two blinds that stopped
    responding to their own individual commands after joining a group:**
    a member's own position was never tracked by THIS entity in the
    first place - that much, in the paragraph above, still holds - but
    the further premise there that a member otherwise keeps updating
    "the normal way" through its own SchellenbergCover no longer holds,
    now that `SchellenbergGroupSubentryFlow`'s own `members` step
    (`config_flow.py`) removes a member's own blind subentry - and with
    it, that member's own cover entity entirely - the moment it is
    selected to be taught this group's shared channel (see that step's
    own docstring for why it happens unconditionally, at that point,
    regardless of pairing method: a motor taught the new channel via its
    own physical button is confirmed to lose its previous pairing, and
    even where an already-paired remote's own button was reportedly used
    instead, this integration has no way to confirm afterward that the
    old pairing actually survived). A member therefore has no tracked
    position anywhere in this integration once it has actually joined a
    group, from any source - not this entity, and not its own former
    cover either, since that no longer exists.

    Every write goes through the same api.control_blind_with_retry()/
    control_blind_stop() an individual SchellenbergCover's own
    async_open_cover()/async_close_cover()/async_stop_cover() use - not
    the plain, unlocked api.control_blind(), and not api.control_blind_
    exclusive() either (an earlier version of this fix tried that; see
    below for why it wasn't enough). cancel_pending_move() runs first,
    unconditionally, the same as every other cover's own open/close/stop
    - corrected in review: this entity's own write does have a retry
    loop of its own under this exact (device_id, enum) identity, inside
    control_blind_with_retry()/control_blind_stop() themselves (busy-
    retry, up to 30s); without cancel_pending_move(), a stop issued
    while an earlier open/close is still retrying would not actually end
    that retry, so the earlier command could keep going out after the
    stop. cancel_pending_move() alone was not quite enough on its own,
    found in review (K1): control_blind_with_retry()'s own cancellation
    check used to run only at the top of its retry loop, before
    acquiring the lock, so a move still queued there when a stop won the
    lock race and finished could still go on to send right after it -
    this entity's own stop being overtaken by its own group's still-
    queued open/close. Closed by re-checking cancellation a second time,
    right before the write itself (api.py).

    That second check, in turn, made a genuinely cancelled call
    indistinguishable from a real send failure further found in review
    (N1/N3/N7): both this class's own async_open_cover()/async_close_
    cover() and SchellenbergCover's own mirrors used to treat "cancelled
    before it reached the stick" as "failed to reach the stick", which
    threw an unwarranted HomeAssistantError for an intentional abort
    (e.g. a stop right after an open) and, on the individual-cover side,
    cleared a newer command's own already-live target. api.py's
    control_blind_with_retry() now raises MoveCancelled for a
    cancellation instead of returning False for it, so every caller can
    catch it and return quietly rather than reusing its genuine-failure
    handling for an abort it asked for.

    **Fixed, traced from a real installation: a group command sent via
    the plain, unlocked control_blind() could collide on the wire with
    another blind on the same hub's own individual move or stop still in
    flight** - never a group *member's* own move, since
    SchellenbergGroupSubentryFlow's `members` step removes a member's
    own entity entirely on joining (see above): the blind actually
    colliding is necessarily some other, non-member blind sharing this
    same hub. **Revised after further review: control_blind_exclusive()
    alone does not actually close this gap.** It never waits for the
    transmitter to go idle before writing - unlike control_blind_with_
    retry()/control_blind_stop(), which both do, under the same lock -
    so a group write can still land mid-transmission of whatever this
    hub is already sending, get "tE" (busy) back, and simply be dropped:
    control_blind_exclusive() does not retry on "tE" either, by design
    (see its own docstring in api.py - it exists for a different class
    of caller, one with no position to protect and nothing worth
    retrying for). Switched to control_blind_with_retry()/control_blind_
    stop() instead - the same machinery an individual blind's own
    command already relies on for exactly this - even though this
    entity still has no tracked position of its own to protect: what
    matters here is that the command actually reaches the motor at
    least once, which only these two give any real assurance of.
    """

    _attr_has_entity_name = True
    _attr_assumed_state = True
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
    )

    def __init__(
        self,
        *,
        api: SchellenbergUsbApi,
        subentry_id: str,
        group_name: str,
        group_device_id: str,
        group_enum: str,
    ) -> None:
        """Initialize a group cover from its subentry's saved shared identity."""
        self._api = api
        self._subentry_id = subentry_id
        self._group_name = group_name
        self._group_device_id = group_device_id.upper()
        self._group_enum = group_enum.upper()
        self._attr_unique_id = f"{DOMAIN}_group_{subentry_id}"
        self._attr_name = None
        # None (unknown) until this entity actually sends an open/close
        # itself - never assumed from nothing, and never corrected by a
        # member's own real position (this entity has no subscription to
        # any member's state; see the class docstring for why that
        # member-level correction is unnecessary for this entity's own,
        # deliberately coarse state).
        self._attr_is_closed: bool | None = None
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, f"group_{subentry_id}")},
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to this group's own live shared-identity updates."""
        await super().async_added_to_hass()

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_GROUP_IDENTITY_UPDATED,
                self._handle_group_identity_updated,
            )
        )

    @callback
    def _handle_group_identity_updated(
        self, subentry_id: str, device_id: str, enum: str
    ) -> None:
        """Apply a live CONF_GROUP_DEVICE_ID/CONF_GROUP_ENUM change.

        SIGNAL_GROUP_IDENTITY_UPDATED is hub-wide (fired once per
        `_on_entry_updated()` call, see that signal's own comment in
        const.py), so it is matched against this entity's own
        `_subentry_id` - the subentry_id payload lets this handler
        identify its own subentry directly, without re-deriving any
        device/command-identity fallback chain.

        The new identity is transmit-only (used by async_open_cover's/
        async_close_cover's/async_stop_cover's own api calls below) and
        is never reflected in this entity's state or attributes, so no
        self.async_write_ha_state() call is needed here.
        """
        if subentry_id != self._subentry_id:
            return

        self._group_device_id = device_id.upper()
        self._group_enum = enum.upper()
        _LOGGER.info(
            "Group cover %s shared identity updated to device_id=%s enum=%s",
            self._subentry_id,
            self._group_device_id,
            self._group_enum,
        )

    def _raise_command_failed(self, key: str) -> None:
        """Raise the same translated, user-visible failure every other
        cover in this integration raises when a write never reaches the
        stick - see SchellenbergCover's own async_open_cover/async_close_
        cover/async_stop_cover for the established pattern.

        Found in review: this entity's own open/close/stop used to update
        (or silently skip updating) self._attr_is_closed based on whether
        the write succeeded, but never surfaced a failure to whoever
        called the service - a command lost to a busy/disconnected stick
        looked, from the UI, identical to one that worked.
        """
        reason = _translate_block_reason(
            self.hass, self._api.transmit_block_reason
        ) or _runtime_translation_text(self.hass, "command_not_sent")
        raise HomeAssistantError(
            _runtime_translation_text(
                self.hass, key, name=self._group_name, reason=reason
            )
        )

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Send one open command to the shared group identity.

        Via control_blind_with_retry(), not the plain control_blind() this
        class used to call directly, and not control_blind_exclusive()
        either - see the class docstring for why neither of those
        actually closes the real-world collision this was fixed for.
        cancel_pending_move() runs first - see the class docstring.

        move_resends=0: found in review - control_blind_with_retry()
        otherwise spawns MOVE_COMMAND_EXTRA_RESENDS (const.py, 2 by
        default) additional writes of its own in the background after
        this call returns, for an individual blind's own benefit (best-
        effort RF reliability on top of position tracking) - and, there,
        skipped early the moment a real STARTED_MOVING echo on that exact
        device_id/action confirms the motor already got the first one
        (_move_echo_confirmed_at, api.py). This entity's own shared
        group identity is a teach-in channel, not a real motor's own
        status identity, so no such echo can ever arrive for it - every
        configured resend would always fire in full, silently sending
        this command up to three times instead of once. Explicitly
        disabled instead, to keep the "exactly one frame per action"
        behavior this class was built with (see the class docstring).

        Catches MoveCancelled (api.py) rather than letting it propagate -
        this call being cancelled before it reached the stick, by a stop
        or a newer group command, is an intentional abort, not a failure
        (found in review, N3/N7): it must not surface as a
        HomeAssistantError, nor overwrite self._attr_is_closed here, since
        whatever did the cancelling has already made it stale.
        """
        self._api.cancel_pending_move(self._group_device_id, self._group_enum)
        try:
            sent = await self._api.control_blind_with_retry(
                self._group_enum,
                CMD_UP,
                device_id=self._group_device_id,
                source="cover",
                move_resends=0,
            )
        except MoveCancelled:
            _LOGGER.debug(
                "Group open command for %s was cancelled before it "
                "reached the stick; leaving whatever superseded it alone",
                self._group_device_id,
            )
            return
        if not sent:
            self._raise_command_failed("cover_open_failed")
        self._attr_is_closed = False
        self.async_write_ha_state()

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Send one close command to the shared group identity.

        Via control_blind_with_retry() - see async_open_cover()'s own
        docstring for why, move_resends=0 and the MoveCancelled handling
        included.
        """
        self._api.cancel_pending_move(self._group_device_id, self._group_enum)
        try:
            sent = await self._api.control_blind_with_retry(
                self._group_enum,
                CMD_DOWN,
                device_id=self._group_device_id,
                source="cover",
                move_resends=0,
            )
        except MoveCancelled:
            _LOGGER.debug(
                "Group close command for %s was cancelled before it "
                "reached the stick; leaving whatever superseded it alone",
                self._group_device_id,
            )
            return
        if not sent:
            self._raise_command_failed("cover_close_failed")
        self._attr_is_closed = True
        self.async_write_ha_state()

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Send one stop command to the shared group identity.

        Via control_blind_stop() - the same priority-queued, bounded-
        budget stop path an individual blind's own async_stop_cover()
        uses, rather than control_blind_with_retry()'s own open-ended
        retry (never appropriate for a stop - see control_blind_with_
        retry()'s own docstring in api.py) or control_blind_exclusive()'s
        un-retried single write (see the class docstring for why that
        alone was not enough: a stop lost to "tE" is exactly the failure
        this method exists to avoid). Only FAILED is treated as this
        command never reaching the stick - UNCONFIRMED still means a
        write went out, same as for an individual blind's own manual
        stop. Leaves self._attr_is_closed exactly as it was: a stop can
        land anywhere between fully open and fully closed, and this
        entity has no real position estimate to update it with - see the
        class docstring for why that is never invented here.

        stop_resends=0: the identical reasoning as async_open_cover()'s
        own move_resends=0 - control_blind_stop()'s own STOP_COMMAND_
        EXTRA_RESENDS otherwise fire unconditionally for this entity's
        shared, non-motor identity, with no echo ever available to skip
        them early.
        """
        self._api.cancel_pending_move(self._group_device_id, self._group_enum)
        stop_outcome = await self._api.control_blind_stop(
            self._group_enum,
            device_id=self._group_device_id,
            source="cover",
            stop_resends=0,
        )
        if stop_outcome is StopOutcome.FAILED:
            self._raise_command_failed("cover_stop_failed")
        self.async_write_ha_state()
