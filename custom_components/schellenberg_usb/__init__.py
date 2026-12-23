"""The Schellenberg USB Stick integration.

Imports `probatio` directly instead of `voluptuous` for schema validation -
see this file's own import comment below for why. `config_flow.py`,
`options_flow.py`, and `options_flow_calibration.py` do the same, for the
same reason.
"""

from __future__ import annotations

import logging
from types import MappingProxyType
from typing import Any, NamedTuple

# Home Assistant Core replaced voluptuous with its own "probatio" validation
# engine in Core 2026.9, aliasing the `voluptuous` import to it in
# sys.modules at runtime so `import voluptuous as vol` kept working
# unmodified - but mypy cannot see that runtime alias, so it still resolved
# `vol.Schema` to the real (now-unused) voluptuous.schema_builder.Schema, an
# unrelated type from the probatio.schema.Schema Home Assistant's own typed
# APIs (FlowHandler.async_show_form, ServiceRegistry.async_register) have
# declared since that same release - hence the `[[tool.mypy.overrides]]
# module = "voluptuous.*"` suppression this migration removes from
# pyproject.toml. Importing probatio directly, as Home Assistant Core
# itself now does, removes both the mismatch and the suppression it
# needed: every symbol used across these four files (Schema, Required,
# Optional, In, Invalid, Marker, ALLOW_EXTRA) exists in probatio under the
# same name with the same behavior. probatio is deliberately NOT listed as
# its own manifest.json requirement - hassfest rejects that outright
# ("is a dependency of Home Assistant itself and must not be listed in the
# manifest of a custom integration"), since Home Assistant bundles it
# itself from Core 2026.9 onward. That is why hacs.json's own declared
# minimum Home Assistant version was raised to 2026.9.0 alongside this
# migration: on any older Core, probatio would not exist as an installed
# package at all, and this import would fail outright.
import probatio
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.typing import ConfigType

from .api import SchellenbergUsbApi
from .blind_id import claim_blind_id
from .const import (
    CMD_DOWN,
    CMD_STOP,
    CMD_UP,
    CONF_BLIND_ID,
    CONF_CLOSE_TIME,
    CONF_COMMAND,
    CONF_CONFIG_ENTRY_ID,
    CONF_DEVICE_ID,
    CONF_ENUM,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_ENUM,
    CONF_GROUP_MEMBER_NAMES,
    CONF_GROUP_MEMBERS,
    CONF_GROUP_NAME,
    CONF_INITIAL_POSITION,
    CONF_INVERT_DIRECTION,
    CONF_LAST_CALIBRATION,
    CONF_LAST_CONFIRMED_POSITION,
    CONF_OPEN_TIME,
    CONF_SERIAL_PORT,
    DOMAIN,
    PLATFORMS,
    SERVICE_TEST_COMMAND,
    SIGNAL_GROUP_IDENTITY_UPDATED,
    SIGNAL_INVERT_DIRECTION_UPDATED,
    SIGNAL_STICK_STATUS_UPDATED,
    SUBENTRY_TYPE_BLIND,
    SUBENTRY_TYPE_GROUP,
    SUBENTRY_TYPE_HUB,
    SchellenbergConfigEntry,
)
from .device_registry_compat import (
    async_device_on_subentry_compat,
    async_get_device_by_identifier_compat,
    async_reassign_device_subentry_compat,
)
from .runtime_translation_text import (
    runtime_translation_text as _runtime_translation_text,
)

_LOGGER = logging.getLogger(__name__)


@callback
def _async_backfill_blind_ids(
    hass: HomeAssistant, entry: SchellenbergConfigEntry
) -> bool:
    """Assign every blind subentry a stable, collision-free blind ID.

    Needed for subentries created before the stable blind-ID migration
    (or restored from an export that predates it), which have no
    `CONF_BLIND_ID` of their own yet. Persists the assigned ID onto
    the subentry so it survives this call. Returns whether any
    subentry was actually changed.
    """
    used_ids: set[str] = set()
    changed = False
    for subentry in list(entry.subentries.values()):
        if subentry.subentry_type != SUBENTRY_TYPE_BLIND:
            continue
        blind_id, needs_update = claim_blind_id(
            subentry.data.get(CONF_BLIND_ID), used_ids
        )
        if not needs_update:
            continue
        data = dict(subentry.data)
        data[CONF_BLIND_ID] = blind_id
        hass.config_entries.async_update_subentry(entry, subentry, data=data)
        changed = True
        _LOGGER.info("Assigned stable blind ID %s to %s", blind_id, subentry.title)
    return changed


CONFIG_SCHEMA = probatio.Schema(
    {DOMAIN: cv.config_entry_only_config_schema(DOMAIN)},
    extra=probatio.ALLOW_EXTRA,
)


def _validate_device_id(value: str) -> str:
    """Normalize `value` to uppercase hex and reject anything else.

    Used as a probatio validator for the `test_command` service's
    device-ID field; raises `probatio.Invalid` for anything that is not
    exactly six hexadecimal characters.
    """
    normalized = cv.string(value).strip().upper()
    if len(normalized) != 6 or any(
        character not in "0123456789ABCDEF" for character in normalized
    ):
        raise probatio.Invalid("device ID must be six hexadecimal characters")
    return normalized


def _validate_device_enum(value: str) -> str:
    """Normalize `value` to uppercase hex and reject anything else.

    Used as a probatio validator for the `test_command` service's
    enum field; raises `probatio.Invalid` for anything that is not exactly
    two hexadecimal characters.
    """
    normalized = cv.string(value).strip().upper()
    if len(normalized) != 2 or any(
        character not in "0123456789ABCDEF" for character in normalized
    ):
        raise probatio.Invalid("enum must be two hexadecimal characters")
    return normalized


TEST_COMMAND_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_DEVICE_ID): _validate_device_id,
        probatio.Required(CONF_ENUM): _validate_device_enum,
        probatio.Required(CONF_COMMAND): probatio.In({"open", "close", "stop"}),
        probatio.Optional(CONF_CONFIG_ENTRY_ID): cv.string,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration-wide `test_command` service.

    This runs once regardless of how many hub config entries exist;
    per-hub setup (connecting to the stick, creating entities) happens
    separately in `async_setup_entry` for each one.
    """
    _LOGGER.info("Setting up Schellenberg USB integration")

    async def _handle_test_command(call: ServiceCall) -> None:
        """Run the `test_command` service call against the right hub.

        Resolves which loaded hub's API to use: the explicitly
        requested `CONF_CONFIG_ENTRY_ID` if given, otherwise the
        single loaded hub if there is exactly one - raising
        `ServiceValidationError` to ask the caller to disambiguate
        when neither applies. Also raises `ServiceValidationError` if
        the stick rejects the write outright; a busy/offline stick
        that still accepts the write and answers later is not treated
        as a failure here.
        """
        requested_entry_id = call.data.get(CONF_CONFIG_ENTRY_ID)
        loaded_entries: list[tuple[SchellenbergConfigEntry, SchellenbergUsbApi]] = []
        for candidate in hass.config_entries.async_entries(DOMAIN):
            # A not-yet-loaded entry has no runtime_data attribute at all;
            # skip it instead of letting AttributeError abort the loop.
            api = getattr(candidate, "runtime_data", None)
            if isinstance(api, SchellenbergUsbApi):
                loaded_entries.append((candidate, api))

        if requested_entry_id:
            api = next(
                (
                    candidate_api
                    for candidate, candidate_api in loaded_entries
                    if candidate.entry_id == requested_entry_id
                ),
                None,
            )
            if api is None:
                raise ServiceValidationError(
                    _runtime_translation_text(
                        hass,
                        "service_entry_not_loaded",
                        entry_id=requested_entry_id,
                    )
                )
        elif len(loaded_entries) == 1:
            api = loaded_entries[0][1]
        else:
            raise ServiceValidationError(
                _runtime_translation_text(hass, "service_need_single_entry")
            )

        requested_command = call.data[CONF_COMMAND]
        action = {
            "open": CMD_UP,
            "close": CMD_DOWN,
            "stop": CMD_STOP,
        }[requested_command]
        _LOGGER.warning(
            "test_command service called command_requested=%s device_id=%s enum=%s "
            "config_entry_id=%s connected=%s mode=%s ready=%s pairing=%s "
            "transmitter_active=%s busy_latched=%s",
            requested_command,
            call.data[CONF_DEVICE_ID],
            call.data[CONF_ENUM],
            requested_entry_id or "auto",
            api.is_connected,
            api.device_mode or "unknown",
            api.transmit_ready,
            api.pairing_active,
            api.transmitter_active,
            api.busy_latched,
        )
        if not await api.control_blind_exclusive(
            call.data[CONF_ENUM],
            action,
            device_id=call.data[CONF_DEVICE_ID],
            source="service",
        ):
            _LOGGER.error(
                "test_command service failed command_requested=%s device_id=%s "
                "enum=%s reason=%s",
                requested_command,
                call.data[CONF_DEVICE_ID],
                call.data[CONF_ENUM],
                api.transmit_block_reason or "serial write failed",
            )
            raise ServiceValidationError(
                _runtime_translation_text(hass, "service_command_not_queued")
            )
        _LOGGER.warning(
            "test_command service result command_requested=%s device_id=%s enum=%s "
            "result=written_awaiting_ack",
            requested_command,
            call.data[CONF_DEVICE_ID],
            call.data[CONF_ENUM],
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_TEST_COMMAND,
        _handle_test_command,
        schema=TEST_COMMAND_SCHEMA,
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: SchellenbergConfigEntry
) -> bool:
    """Set up one Schellenberg USB hub config entry.

    Ignored for a non-hub entry (no `CONF_SERIAL_PORT`). Creates the
    `SchellenbergUsbApi` and starts connecting to the stick as its own
    background task rather than awaiting it here, so a slow or
    failing serial port does not block setup. Ensures the hub's own
    config subentry and device-registry device exist, creating or
    reassigning them as needed, backfills stable blind IDs onto any
    subentry that predates that migration, then forwards setup to the
    cover/sensor/switch platforms. Finally wires an update listener
    that reloads the whole entry - disconnecting and reconnecting the
    stick - only when a subentry was actually added, removed, or had
    a field change with no live-update path of its own; see
    `reload_ignored_subentry_data_keys` below for why pure calibration
    updates, and a handful of other fields, are deliberately excluded
    from that comparison. Of those excluded fields, renaming a blind or
    group (its subentry title), changing a blind's CONF_INVERT_DIRECTION,
    and changing a group's shared CONF_GROUP_DEVICE_ID/CONF_GROUP_ENUM
    identity are all instead applied live by that same listener - a
    device-registry name push for a rename, a dispatcher signal
    (SIGNAL_INVERT_DIRECTION_UPDATED/SIGNAL_GROUP_IDENTITY_UPDATED) for
    the other two - without ever touching the serial connection or
    resetting every other cover's dashboard "last changed" timestamp.
    CONF_GROUP_MEMBERS and its sibling CONF_GROUP_MEMBER_NAMES need no live
    propagation at all: nothing outside config_flow.py ever reads either
    back as a live value - diagnostics.py's own group diagnostics does read
    both, but only to report the raw saved data verbatim, the same opaque
    (member_names: human-readable) historical record described in each
    field's own comment in const.py, not to drive any behavior that a live
    update could affect.
    """
    if CONF_SERIAL_PORT not in entry.data:
        _LOGGER.warning(
            "Received async_setup_entry for non-hub entry %s, ignoring", entry.entry_id
        )
        return False

    _LOGGER.info("Setting up hub entry: %s", entry.title)

    port = entry.data[CONF_SERIAL_PORT]
    api = SchellenbergUsbApi(hass, port)

    entry.runtime_data = api

    api.start_connecting()

    async def _async_handle_hass_stop(_event: Event) -> None:
        """Disconnect the USB stick when Home Assistant itself is stopping.

        async_unload_entry() below already disconnects the stick on an
        ordinary reload/remove/disable, but Home Assistant does not call
        that for every loaded entry on a full Core stop/restart - until
        now, only cover.py's own per-entity EVENT_HOMEASSISTANT_STOP
        listener ran at that point, freezing each blind's own position
        estimate but leaving this hub's shared serial connection itself
        open for the process teardown to close however it happened to,
        rather than the same clean, intentional close() a reload already
        gets.
        """
        await api.disconnect()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_handle_hass_stop)
    )

    hub_subentry = next(
        (s for s in entry.subentries.values() if s.subentry_type == SUBENTRY_TYPE_HUB),
        None,
    )
    if hub_subentry is None:
        _LOGGER.debug("Creating hub subentry for entry %s", entry.entry_id)
        hub_subentry = ConfigSubentry(
            data=MappingProxyType({}),
            subentry_type=SUBENTRY_TYPE_HUB,
            title="Hub",
            unique_id=None,
        )
        hass.config_entries.async_add_subentry(entry, hub_subentry)

    device_registry = dr.async_get(hass)

    # Device identifiers are scoped per config entry since HA 2026.9; see
    # device_registry_compat.py for the lookup that works on older releases too.
    hub_device = async_get_device_by_identifier_compat(
        device_registry, (DOMAIN, entry.entry_id), entry.entry_id
    )

    if hub_device is None:
        hub_device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=hub_subentry.subentry_id,
            identifiers={(DOMAIN, entry.entry_id)},
            name="Schellenberg USB Stick",
            manufacturer="Schellenberg",
            model=_runtime_translation_text(hass, "device_model"),
        )
    elif not async_device_on_subentry_compat(
        hub_device, entry.entry_id, hub_subentry.subentry_id
    ):
        async_reassign_device_subentry_compat(
            device_registry, hub_device, entry.entry_id, hub_subentry.subentry_id
        )
    hub_device_id = hub_device.id

    @callback
    def _handle_stick_status_for_device_registry() -> None:
        """Keep the hub device's reported firmware version current.

        device_version is None until the stick has been verified, which
        normally happens after entity platforms are already set up, so the
        DeviceInfo captured once at entity-construction time (switch/sensor)
        never gets refreshed on its own.
        """
        if api.device_version:
            device_registry.async_update_device(
                hub_device_id, sw_version=api.device_version
            )

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, SIGNAL_STICK_STATUS_UPDATED, _handle_stick_status_for_device_registry
        )
    )

    _async_backfill_blind_ids(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Fields a reload would not actually need to pick up, so persisting
    # them must not also force one (which would disconnect/rebuild every
    # cover on the hub and reset every "last changed" timestamp, not just
    # the one blind that changed). Two different sub-categories here:
    #
    # - CONF_OPEN_TIME/CONF_CLOSE_TIME are already picked up live via a
    #   dispatcher signal (calibration, via cover.py's
    #   _handle_calibration_completed). CONF_INITIAL_POSITION and
    #   CONF_LAST_CONFIRMED_POSITION are startup-only fallbacks that the
    #   same write already updating them (manual position sync / cover.py's
    #   own durable confirmed-position call sites) has, by definition,
    #   already applied live too - a reload would only make a fresh
    #   async_added_to_hass() re-read the same value the running entity
    #   already has. CONF_LAST_CALIBRATION is different again: it is
    #   diagnostics-only (diagnostics.py), with no live-entity
    #   representation that could ever go stale in the first place. None of
    #   these five need any active push from `_on_entry_updated` itself -
    #   whatever already wrote them has, by construction, already applied
    #   the live effect too.
    #
    # - CONF_GROUP_MEMBERS, CONF_GROUP_MEMBER_NAMES, CONF_GROUP_DEVICE_ID,
    #   CONF_GROUP_ENUM, CONF_GROUP_NAME, and CONF_INVERT_DIRECTION have no
    #   such existing independent mechanism. CONF_GROUP_MEMBERS,
    #   CONF_GROUP_MEMBER_NAMES, and CONF_GROUP_NAME need none at all -
    #   grepping the whole integration confirms nothing outside
    #   config_flow.py ever reads any of the three back as a live value (a
    #   group rename is now pushed from `subentry.title` directly, never
    #   from CONF_GROUP_NAME - see the live-field pass below), the same
    #   inert category as CONF_LAST_CALIBRATION above; CONF_GROUP_NAME is
    #   kept in `.data` only as a record of what was typed into the form at
    #   creation - there is no reconfigure path to rewrite it afterward
    #   anymore, and CONF_GROUP_MEMBER_NAMES exists purely so diagnostics.py
    #   can still name a member once CONF_GROUP_MEMBERS's own subentry_ids
    #   no longer resolve to anything (see both fields' own comments in
    #   const.py). The other two (CONF_GROUP_DEVICE_ID,
    #   CONF_GROUP_ENUM) and CONF_INVERT_DIRECTION each have a live-entity
    #   representation that genuinely would go stale without help, so
    #   `_on_entry_updated` below actively drives their live update itself
    #   (SIGNAL_GROUP_IDENTITY_UPDATED/SIGNAL_INVERT_DIRECTION_UPDATED
    #   dispatcher signals) - see `_subentry_live_fields_snapshot` and the
    #   live-field pass inside `_on_entry_updated` below. That active push
    #   is what makes excluding them from this reload-triggering comparison
    #   safe.
    #
    # Any other field change still reloads - including a blind's own
    # CONF_COMMAND_DEVICE_ID/CONF_COMMAND_ENUM/CONF_STATUS_DEVICE_ID/
    # CONF_STATUS_ENUM/CONF_SECONDARY_STATUS_IDENTITIES, which are genuine
    # RF-identity corrections entangled with api.py's shared cross-entity
    # registry, where a reload is correct, expected behavior, and
    # CONF_MOVE_RESENDS/CONF_STOP_RESENDS/CONF_MOVE_RESEND_DELAY/
    # CONF_STOP_RESEND_DELAY, which - unlike the identity fields above -
    # have no registry entanglement of their own (each is read once into a
    # single plain attribute on SchellenbergCover and passed straight
    # through into api.py's own command calls) but are rarely-tweaked
    # tuning values, not something worth the live-update plumbing below for
    # fields this infrequently changed. Scoping that reload down to just the
    # one changed subentry (instead of the whole hub) - for any of the
    # fields in this paragraph - was investigated and rejected: Home Assistant
    # 2026.10.4 has no subentry-scoped reload/unload primitive of its own
    # (config_entries.py's async_reload()/async_forward_entry_setups()/
    # async_unload_platforms() all operate on the whole entry;
    # async_add_subentry()/async_remove_subentry()/async_update_subentry()
    # only touch the data model, not entity lifecycle), and hand-rolling one
    # would mean: reaching
    # into EntityPlatform.async_remove_entity() - a private method with no
    # supported way for an integration to obtain its own live EntityPlatform
    # instance (Entity.async_remove() alone only marks the entity
    # unavailable, it does not deregister it, so a freshly re-added entity
    # with the same unique_id would then collide with one the platform still
    # thinks is live); adding new, currently-nonexistent unregister logic to
    # api.py's register_entity()/_registered_devices/_registered_entity_keys
    # (designed to be populated once at setup and never cleaned up
    # per-entity); and accepting a real, if narrow, window where an
    # in-flight frame for that one blind would find no live registration to
    # route to and be silently dropped while the old entity is torn down and
    # the new one isn't registered yet. Not worth that risk for the identity
    # fields (a deliberate, rare, manual RF re-pairing action, not a routine
    # settings tweak) or worth the engineering effort for the resend/delay
    # fields (safe but rarely-tweaked tuning values) - a full hub reload
    # remains the right trade-off for all of them.
    reload_ignored_subentry_data_keys = (
        CONF_OPEN_TIME,
        CONF_CLOSE_TIME,
        CONF_LAST_CALIBRATION,
        CONF_INITIAL_POSITION,
        CONF_LAST_CONFIRMED_POSITION,
        CONF_GROUP_MEMBERS,
        CONF_GROUP_MEMBER_NAMES,
        CONF_GROUP_DEVICE_ID,
        CONF_GROUP_ENUM,
        CONF_GROUP_NAME,
        CONF_INVERT_DIRECTION,
    )

    def _subentry_reload_snapshot(
        current_entry: SchellenbergConfigEntry,
    ) -> dict[str, tuple[str, str | None, dict[str, Any]]]:
        """Build a comparable snapshot of the entry's current subentries.

        Used to detect whether a subentry was added, removed, or
        meaningfully changed since the last comparison, deliberately
        excluding `reload_ignored_subentry_data_keys` (see the comment
        above this function) since those fields already propagate to
        running entities on their own. Deliberately excludes
        `subentry.title` too (unlike that comment's own fields, this is
        not a `.data` key at all, so the ignore list itself could never
        suppress it) - a pure rename is instead handled live by the
        device-registry push in `_on_entry_updated`'s live-field pass
        below, and must never show up here as a reload-worthy difference.
        """
        return {
            subentry_id: (
                subentry.subentry_type,
                subentry.unique_id,
                {
                    key: value
                    for key, value in subentry.data.items()
                    if key not in reload_ignored_subentry_data_keys
                },
            )
            for subentry_id, subentry in current_entry.subentries.items()
        }

    class _SubentryLiveFields(NamedTuple):
        """Per-subentry fields with their own live-update mechanism.

        Snapshotted separately from `_subentry_reload_snapshot` above
        since these fields are deliberately excluded from the
        reload-triggering comparison (see `reload_ignored_subentry_data_keys`'s
        own comment) and instead need to be diffed on their own, so
        `_on_entry_updated` can push each one's new value live instead.
        """

        title: str
        group_device_id: str | None
        group_enum: str | None
        invert_direction: bool

    def _subentry_live_fields_snapshot(
        current_entry: SchellenbergConfigEntry,
    ) -> dict[str, _SubentryLiveFields]:
        """Build a comparable snapshot of fields with their own live-update path.

        group_device_id/group_enum are only ever populated for a
        SUBENTRY_TYPE_GROUP subentry (None for a blind, which has no shared
        group identity of its own) - mirrors cover.py's own
        SchellenbergGroupCover setup, which only ever reads
        CONF_GROUP_DEVICE_ID/CONF_GROUP_ENUM off a group subentry.
        """
        return {
            subentry_id: _SubentryLiveFields(
                title=subentry.title,
                group_device_id=(
                    str(subentry.data.get(CONF_GROUP_DEVICE_ID, "")).upper() or None
                    if subentry.subentry_type == SUBENTRY_TYPE_GROUP
                    else None
                ),
                group_enum=(
                    str(subentry.data.get(CONF_GROUP_ENUM, "")).upper() or None
                    if subentry.subentry_type == SUBENTRY_TYPE_GROUP
                    else None
                ),
                invert_direction=bool(subentry.data.get(CONF_INVERT_DIRECTION, False)),
            )
            for subentry_id, subentry in current_entry.subentries.items()
        }

    def _push_subentry_rename(subentry_id: str, subentry: ConfigSubentry) -> None:
        """Push a renamed subentry's new title straight into the device registry.

        Looks up the one device already registered on `subentry_id` via
        `async_device_on_subentry_compat` rather than reconstructing a
        blind's `stable_device_id`/a group's `f"group_{subentry_id}"`
        identifier scheme here too - this is simpler and avoids
        duplicating cover.py's own device-identity fallback logic.
        Logs at debug level and does nothing if no such device exists
        (defensive - should not normally happen).

        New name is always `subentry.title` itself, for a blind and a
        group alike. **Fixed before release:** a group's new name used to
        be read as `subentry.data.get(CONF_GROUP_NAME, subentry.title)`,
        on the mistaken assumption (stated in this docstring at the time)
        that the group flow writing `title` and `CONF_GROUP_NAME` to the
        same value on every create/reconfigure meant the two could never
        diverge. That assumption missed Home Assistant's own generic
        subentry-rename action (the one a person reaches by renaming a
        subentry directly in the UI, without going through this
        integration's own multi-step reconfigure flow) - it only ever
        updates `title`, never `.data`, so `CONF_GROUP_NAME` is left
        stale precisely in the one case this function exists to handle.
        Since `CONF_GROUP_NAME` was already present, the `subentry.title`
        fallback never actually triggered, so a group's device name
        silently stopped following its own renames through this path.
        `title` is always current regardless of which rename path was
        used, so it's now the only source read here - matching how a
        blind (which has no separate name data key at all) already
        worked. `cover.py`'s own group-cover setup block and
        `SchellenbergGroupSubentryFlow.async_step_user()`'s reconfigure
        pre-fill had the identical bug and were fixed the same way (that
        pre-fill branch has since been removed entirely, along with the
        rest of group reconfigure support - see
        `SchellenbergGroupSubentryFlow`'s class docstring, second
        "Fixed" paragraph).
        """
        new_name = subentry.title

        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        ):
            if async_device_on_subentry_compat(device, entry.entry_id, subentry_id):
                device_registry.async_update_device(device.id, name=new_name)
                return

        _LOGGER.debug(
            "No device registered for renamed subentry %s; skipping "
            "device-registry name update",
            subentry_id,
        )

    known_subentries = _subentry_reload_snapshot(entry)
    known_live_fields = _subentry_live_fields_snapshot(entry)

    async def _on_entry_updated(
        hass_instance: HomeAssistant, updated_entry: SchellenbergConfigEntry
    ) -> None:
        """Apply live field updates, then reload the entry if still needed.

        Registered as the config entry's update listener. Two independent
        passes run on every single call:

        1. A live-field pass (always runs, unconditionally - see below)
           that diffs `_subentry_live_fields_snapshot` against the one
           taken at the last call and, for each subentry present in both
           snapshots, pushes a renamed title straight into the device
           registry and/or dispatches SIGNAL_GROUP_IDENTITY_UPDATED /
           SIGNAL_INVERT_DIRECTION_UPDATED for the one live entity that
           cares. A subentry missing from either snapshot is skipped: one
           only in the new snapshot is brand new and already gets its
           correct values from entity construction on the reload that
           adding it unconditionally triggers anyway (see pass 2); one
           only in the old snapshot is being removed and needs no live
           update.
        2. The existing reload-decision pass: compares a fresh
           `_subentry_reload_snapshot` against the one taken at the last
           reload (or at setup) and, only on a real difference, performs a
           full `async_reload` - disconnecting the serial port and
           rebuilding every entity on this hub.

        Pass 1 always runs even when pass 2 also triggers a reload on the
        same call (e.g. a single `async_step_edit` form submission can
        change both a blind's title/invert_direction AND its command
        identity at once) - the device-registry push / dispatcher signal
        is redundant-but-harmless in that case, since the reload that
        follows rebuilds the entity from the current subentry data anyway
        and arrives at the exact same values. Never skip pass 1 just
        because pass 2 is also about to reload.
        """
        nonlocal known_subentries, known_live_fields

        current_live_fields = _subentry_live_fields_snapshot(updated_entry)
        for subentry_id, current_fields in current_live_fields.items():
            previous_fields = known_live_fields.get(subentry_id)
            if previous_fields is None:
                continue
            subentry = updated_entry.subentries.get(subentry_id)
            if subentry is None:
                continue

            if current_fields.title != previous_fields.title:
                _push_subentry_rename(subentry_id, subentry)

            if (
                subentry.subentry_type == SUBENTRY_TYPE_GROUP
                and (
                    current_fields.group_device_id != previous_fields.group_device_id
                    or current_fields.group_enum != previous_fields.group_enum
                )
                and current_fields.group_device_id is not None
                and current_fields.group_enum is not None
            ):
                async_dispatcher_send(
                    hass_instance,
                    SIGNAL_GROUP_IDENTITY_UPDATED,
                    subentry_id,
                    current_fields.group_device_id,
                    current_fields.group_enum,
                )

            if (
                subentry.subentry_type == SUBENTRY_TYPE_BLIND
                and current_fields.invert_direction != previous_fields.invert_direction
            ):
                async_dispatcher_send(
                    hass_instance,
                    SIGNAL_INVERT_DIRECTION_UPDATED,
                    subentry_id,
                    current_fields.invert_direction,
                )
        known_live_fields = current_live_fields

        current_subentries = _subentry_reload_snapshot(updated_entry)
        if current_subentries != known_subentries:
            _LOGGER.info(
                "Subentry configuration changed; reloading entry %s", entry.entry_id
            )
            known_subentries = current_subentries
            await hass_instance.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_on_entry_updated))

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: SchellenbergConfigEntry
) -> bool:
    """Unload this hub's platforms and disconnect the USB stick.

    Only disconnects the API if every platform unloaded successfully,
    matching Home Assistant's convention that a failed unload leaves
    the entry's runtime state untouched for a possible retry.
    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        api: SchellenbergUsbApi = entry.runtime_data
        await api.disconnect()

    return unload_ok
