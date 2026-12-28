"""Tests for SchellenbergGroupSubentryFlow (GimpArm/schellenberg_usb#117):
the group-cover config subentry flow, driven through the real flow manager
(hass.config_entries.subentries) the same way test_config_flow.py drives
the blind subentry flow - see that file's own module docstring for why.

Deliberately its own file rather than added to test_config_flow.py: this
flow's whole feature is being much smaller/simpler than the blind pairing
flow (no live-motor test, no calibration), and keeping its tests separate
makes that contrast visible instead of burying a handful of this flow's
own tests inside that file's much larger pairing-flow suite.

**Rewritten for the teach-flow redesign** (GimpArm/schellenberg_usb#117
review): an earlier version of this flow listened for and captured a real
remote's own group-key identity, then cross-validated candidate members
against it. A deep review (and independent verification against the real
protocol code) found that could never actually work for a real,
stick-paired motor - see SchellenbergGroupSubentryFlow's own class
docstring in config_flow.py for the full explanation. The flow now
teaches a freshly reserved shared channel directly to each member's own
motor instead, the same teach_60/finish_40 mechanism an individual
blind's first pairing already uses (api.pair_device_and_wait()). Every
test below that used to mock api.async_discover_status_identities() for
a "capture" step now mocks api.pair_device_and_wait() for a "teach" step
instead; tests that existed purely to cover the old identity-matching
validation (which no longer exists - any already-paired blind can be
taught the shared channel regardless of its own existing identity) were
removed rather than adapted.
"""

from __future__ import annotations

from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigSubentry, SubentryFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schellenberg_usb.api import SchellenbergUsbApi
from custom_components.schellenberg_usb.const import (
    CONF_CLOSE_TIME,
    CONF_DEVICE_ENUM,
    CONF_DEVICE_ID,
    CONF_GROUP_DEVICE_ID,
    CONF_GROUP_ENUM,
    CONF_GROUP_MEMBERS,
    CONF_GROUP_NAME,
    CONF_INVERT_DIRECTION,
    CONF_OPEN_TIME,
    CONF_SERIAL_PORT,
    CONF_STATUS_DEVICE_ID,
    CONF_STATUS_ENUM,
    DOMAIN,
    SUBENTRY_TYPE_BLIND,
    SUBENTRY_TYPE_GROUP,
)

_HUB_ID = "7953A7"


def _build_hub_entry(
    hass: HomeAssistant, connected_api: SchellenbergUsbApi
) -> MockConfigEntry:
    # A real hub always has its own hub_id queried right after connecting
    # (see api.py's start_connecting()) - set directly here the same way
    # test_api.py's own fixtures do, since this flow's teach step reads
    # api.hub_id to build the group's CONF_GROUP_DEVICE_ID.
    connected_api._hub_id = _HUB_ID
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SERIAL_PORT: "/dev/fake"})
    entry.add_to_hass(hass)
    entry.runtime_data = connected_api
    return entry


def _add_blind(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    device_id: str,
    device_enum: str,
    title: str,
) -> ConfigSubentry:
    blind = ConfigSubentry(
        data=MappingProxyType(
            {
                CONF_DEVICE_ID: device_id,
                CONF_DEVICE_ENUM: device_enum,
                CONF_STATUS_DEVICE_ID: device_id,
                CONF_STATUS_ENUM: device_enum,
                CONF_OPEN_TIME: 20.0,
                CONF_CLOSE_TIME: 18.0,
                CONF_INVERT_DIRECTION: False,
            }
        ),
        subentry_type=SUBENTRY_TYPE_BLIND,
        title=title,
        unique_id=f"{device_id}_{device_enum}",
    )
    hass.config_entries.async_add_subentry(entry, blind)
    return blind


def _mock_teach_success(
    monkeypatch: pytest.MonkeyPatch, api: SchellenbergUsbApi
) -> AsyncMock:
    """Make every api.pair_device_and_wait(device_enum=...) call succeed
    immediately, echoing back (api.hub_id, the enum it was asked to
    teach) - exactly the shape a real "sl" acknowledgement confirms (see
    pair_device_and_wait()'s own docstring for why the device_id half is
    always this stick's own hub_id, never anything distinguishing which
    physical motor answered).
    """

    async def _fake_pair(device_enum: str | None = None) -> tuple[str, str]:
        assert device_enum is not None
        return (api.hub_id or _HUB_ID, device_enum)

    mock = AsyncMock(side_effect=_fake_pair)
    monkeypatch.setattr(api, "pair_device_and_wait", mock)
    return mock


def _member_name(result: SubentryFlowResult) -> str:
    """Read the `teach` step's own `member_name` placeholder.

    `description_placeholders` is typed as `Mapping[str, str] | None` -
    mypy (correctly) won't index it without a None check first, which
    every one of this step's own assertions would otherwise have had to
    repeat inline.
    """
    assert result["description_placeholders"] is not None
    return result["description_placeholders"]["member_name"]


async def _start_create(
    hass: HomeAssistant, entry: MockConfigEntry, *, name: str
) -> SubentryFlowResult:
    """Drive a fresh group creation from `user` to the not-yet-submitted
    `members` form.
    """
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_GROUP),
        context={"source": "user"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={CONF_GROUP_NAME: name}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "members"
    return result


async def _submit_members_and_teach_all(
    hass: HomeAssistant,
    flow_id: str,
    member_ids: list[str],
    *,
    mock: AsyncMock,
) -> SubentryFlowResult:
    """Submit the `members` form, then walk the `teach` step once per
    member, confirming each with an empty submission (mirroring how the
    real frontend submits a plain confirmation form with no fields).
    """
    result = await hass.config_entries.subentries.async_configure(
        flow_id, user_input={CONF_GROUP_MEMBERS: member_ids}
    )
    for _ in member_ids:
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "teach"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input={}
        )
    assert mock.await_count == len(member_ids)
    return result


async def test_group_flow_requires_at_least_two_members(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
) -> None:
    """A "group" of one is just that one cover's own existing entity -
    see group_needs_two_members's own text in strings.json. No teaching
    is ever attempted when this validation fails.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )

    result = await _start_create(hass, entry, name="Küche")

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={CONF_GROUP_MEMBERS: [blind.subentry_id]}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "members"
    assert result["errors"] == {CONF_GROUP_MEMBERS: "group_needs_two_members"}


async def test_group_flow_creates_subentry_on_success(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh create reserves channel "01" (the lowest free, valid value,
    with no other group on the hub yet - see identities.reserve_group_
    enum() for why "00" itself is never a candidate), teaches it to both
    selected members one at a time, and saves the subentry with api.hub_id
    as CONF_GROUP_DEVICE_ID - never anything captured from a real remote.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )
    mock = _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    result = await _submit_members_and_teach_all(
        hass,
        result["flow_id"],
        [blind_a.subentry_id, blind_b.subentry_id],
        mock=mock,
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Küche"
    data = result["data"]
    assert data[CONF_GROUP_NAME] == "Küche"
    assert set(data[CONF_GROUP_MEMBERS]) == {blind_a.subentry_id, blind_b.subentry_id}
    assert data[CONF_GROUP_DEVICE_ID] == _HUB_ID
    assert data[CONF_GROUP_ENUM] == "01"

    [group_subentry] = [
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_GROUP
    ]
    assert group_subentry.title == "Küche"


async def test_group_flow_avoids_a_channel_a_legacy_capture_blind_reduces_to(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**Fixed:** _existing_blind_enums() used to exclude any blind whose
    own stored command device_id differed from this hub's own api.hub_id
    (an older, legacy-capture-paired blind, device_id="FFAAFF" here) from
    the pool reserve_group_enum() checks for a collision - on the now-
    confirmed-false theory that such a blind could never collide with
    anything this hub's own group cover transmits, since every blind's
    real on-air sender is this stick's own fixed hub_id regardless of its
    stored device_id. A freshly reserved group channel ("01", the lowest
    free value) would therefore have been handed out even though this
    legacy blind's own enum ("21") reduces to exactly that value
    (enum_reduces_to_group_enum()'s high-nibble-cleared rule) - a real
    collision risk. Now that blind's enum must be counted, so "01" is
    skipped in favor of the next free value, "02".
    """
    entry = _build_hub_entry(hass, connected_api)
    # Not selected as a member - only present so its own enum must still
    # be counted against the reservation.
    _add_blind(
        hass, entry, device_id="FFAAFF", device_enum="21", title="Altes Rolladen"
    )
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )
    mock = _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    result = await _submit_members_and_teach_all(
        hass,
        result["flow_id"],
        [blind_a.subentry_id, blind_b.subentry_id],
        mock=mock,
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_GROUP_ENUM] == "02"


async def test_group_flow_members_step_tolerates_a_stale_member_id(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submitted member_id with no matching subentry does not crash the
    teach step: its display name falls back to the raw id (async_step_
    teach()'s own member_name lookup), teaching still proceeds for it
    like any other selected id, and it still ends up persisted into
    CONF_GROUP_MEMBERS verbatim.

    Not reachable by simply typing an unknown id - the SelectSelector
    itself rejects any value that wasn't one of its own options - but
    reachable by the real race this guards against: a member subentry
    deleted after this step's form was built (with that id as a valid
    option) but before the form was submitted. Simulated here by
    removing the subentry between async_configure calls.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_to_delete = _add_blind(
        hass, entry, device_id="7953A7", device_enum="23", title="Schlafzimmerrolladen"
    )
    mock = _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    deleted_id = blind_to_delete.subentry_id
    assert hass.config_entries.async_remove_subentry(entry, deleted_id)

    result = await _submit_members_and_teach_all(
        hass,
        result["flow_id"],
        [blind_a.subentry_id, deleted_id],
        mock=mock,
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert set(result["data"][CONF_GROUP_MEMBERS]) == {blind_a.subentry_id, deleted_id}


async def test_group_flow_members_step_removes_each_taught_members_own_subentry(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**Fixed, traced from a real installation where two already-paired
    blinds stopped responding to their own individual commands after
    being taught a group's shared channel:** teaching a motor this
    group's shared channel can silently replace its own prior individual
    pairing instead of adding a second one alongside it - confirmed for
    program mode entered via the motor's own button, merely reported (not
    verifiable by software) for program mode entered via an already-paired
    remote's own button plus a stop command - so leaving that blind's own
    subentry in place afterward could strand a cover entity whose motor no
    longer answers to it, regardless of which method was actually used.
    async_step_members() now removes each selected member's own blind
    subentry itself (`hass.config_entries.async_remove_subentry()`), the
    moment that form's own Continue is pressed - before either member has
    actually been taught, not after (see that method's own docstring for
    the trade-off that ordering accepts).

    Checked here at the earliest possible point - right after the
    `members` form is submitted, before even the first `teach`
    confirmation - to prove removal really happens on that submit, not
    merely by the time the whole flow finishes (which every other
    teach-flow test would also satisfy). The `teach` form for each
    member must still show its correct, human-readable name even though
    its own subentry is already gone - proving self._teach_member_names,
    not a now-impossible entry.subentries lookup, is what supplies it.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )
    mock = _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={CONF_GROUP_MEMBERS: [blind_a.subentry_id, blind_b.subentry_id]},
    )

    assert blind_a.subentry_id not in entry.subentries
    assert blind_b.subentry_id not in entry.subentries
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "teach"
    assert _member_name(result) == "Küchenrolladen 2"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={}
    )
    assert _member_name(result) == "Küchenrolladen 3"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock.await_count == 2


async def test_group_flow_members_step_removes_each_taught_members_own_cover_entity(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sibling test just above this one only proves that the member's
    own *subentry data* (`entry.subentries`) is gone - it never had a real
    cover entity to begin with, since `_add_blind()` only ever adds the
    config subentry, not an actual registered entity. That leaves a real,
    narrower gap in coverage: `hass.config_entries.async_remove_subentry()`
    (called by `async_step_members()`, see that method's own docstring)
    clears the entity/device registry entries for a subentry itself,
    synchronously, as part of the same call - a property of Home
    Assistant's own `ConfigEntries.async_remove_subentry()`, confirmed by
    reading its source directly (`ent_reg.async_clear_config_subentry()`
    iterates `self.entities.get_entries_for_config_entry_id(...)` for any
    entry whose own `config_subentry_id` matches and removes it), not
    something this integration's own code does - but nothing in this test
    suite actually proves it for a *real* registered entity, as opposed to
    only the subentry data backing it.

    Registering each member's entity directly via `entity_registry.
    async_get_or_create()` - rather than through `cover.py`'s own
    `async_setup_entry()` - is deliberate, not a shortcut: that function
    only ever *updates* an already-registered entry (the legacy-unique-id
    migration branch, or a subentry_id correction on one that already
    exists); a genuinely brand-new entity is only ever actually registered
    once a real entity platform processes `async_add_entities()` internally
    - a bare `Mock()` standing in for it records the call but performs no
    registration at all, which this test confirmed the hard way before
    being rewritten to register directly instead. Pre-registering here
    with `config_subentry_id` already set reproduces exactly the state a
    real prior `cover.py` setup would have left behind, without needing
    the full entity-platform machinery this suite otherwise never spins up.

    This does not need a real hub reload to hold: `async_remove_subentry()`'s
    own registry cleanup is unconditional and immediate, independent of the
    separate, genuinely asynchronous reload that `__init__.py`'s
    `_on_entry_updated` listener schedules afterward to resync this
    integration's own live in-memory state.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )

    entity_registry = er.async_get(hass)
    blind_a_entity_id = entity_registry.async_get_or_create(
        "cover",
        DOMAIN,
        f"{DOMAIN}_blind_{blind_a.subentry_id}",
        config_entry=entry,
        config_subentry_id=blind_a.subentry_id,
    ).entity_id
    blind_b_entity_id = entity_registry.async_get_or_create(
        "cover",
        DOMAIN,
        f"{DOMAIN}_blind_{blind_b.subentry_id}",
        config_entry=entry,
        config_subentry_id=blind_b.subentry_id,
    ).entity_id
    assert entity_registry.async_get(blind_a_entity_id) is not None
    assert entity_registry.async_get(blind_b_entity_id) is not None

    _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={CONF_GROUP_MEMBERS: [blind_a.subentry_id, blind_b.subentry_id]},
    )

    assert entity_registry.async_get(blind_a_entity_id) is None
    assert entity_registry.async_get(blind_b_entity_id) is None


async def test_group_flow_accepts_a_blind_re_paired_onto_a_former_members_identity(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reverse-direction scenario traced by hand in review, not previously
    covered by any test: a motor that was once an individually-paired
    blind, then lost that subentry by joining a group
    (async_step_members() - see that method's own docstring), can
    naturally end up re-paired as an ordinary blind again later (nothing
    about pairing a motor checks whether it used to belong to a group) -
    and a person could then try to put that re-paired blind into a second,
    unrelated group.

    Nothing should go wrong here by construction: `_existing_blind_enums()`
    re-derives its collision set from this hub's own currently-live blind
    subentries every time a group is created, never from anything cached
    about a past group - so a re-paired blind reusing its old command enum
    is indistinguishable from any other live blind as far as this flow is
    concerned. This test exists to prove that empirically rather than only
    by reading the code, with enum values chosen to check both directions
    at once: that a reduced value a now-*deleted* blind used to occupy
    (blind_b's own "02", below) becomes available again, while a reduced
    value the *re-paired* blind still occupies ("01") stays correctly
    excluded - proving `reserve_group_enum()` picks this up fresh from
    live state rather than from anything cached about the first group.
    """
    entry = _build_hub_entry(hass, connected_api)
    # 0x11 and 0x22's own high nibble cleared reduce to "01"/"02"
    # respectively (enum_reduces_to_group_enum()'s rule) - chosen
    # deliberately distinct from each other so each one's later
    # availability can be checked independently.
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="11", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="22", title="Küchenrolladen 3"
    )
    mock = _mock_teach_success(monkeypatch, connected_api)

    result = await _start_create(hass, entry, name="Küche")
    result = await _submit_members_and_teach_all(
        hass,
        result["flow_id"],
        [blind_a.subentry_id, blind_b.subentry_id],
        mock=mock,
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # "01"/"02" both excluded (blind_a/blind_b's own reduced enums), so the
    # first free candidate is "03".
    assert result["data"][CONF_GROUP_ENUM] == "03"
    assert blind_a.subentry_id not in entry.subentries
    assert blind_b.subentry_id not in entry.subentries

    # The same physical motor as blind_a - same device_id/enum - re-paired
    # as a brand-new individual blind subentry, with a new subentry_id of
    # its own; nothing about pairing checks for, or is affected by, the
    # fact that this device_id/enum previously belonged to a now-deleted
    # blind subentry. blind_c (-> "04") is an unrelated, never-grouped
    # blind, included only so this second group has the required two
    # members.
    re_paired_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="11", title="Küchenrolladen 2"
    )
    blind_c = _add_blind(
        hass, entry, device_id="7953A7", device_enum="44", title="Küchenrolladen 4"
    )
    # _submit_members_and_teach_all() asserts mock.await_count against just
    # this call's own member count - reset the running total the first
    # group's own two teach calls already left on this same mock.
    mock.reset_mock()

    result = await _start_create(hass, entry, name="Küche 2")
    result = await _submit_members_and_teach_all(
        hass,
        result["flow_id"],
        [re_paired_a.subentry_id, blind_c.subentry_id],
        mock=mock,
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # "01" (re_paired_a) and "04" (blind_c) excluded as individual blind
    # enums, "03" excluded as the first group's own saved CONF_GROUP_ENUM -
    # but "02" is free again now that blind_b's own subentry is gone, so
    # that - not "01" - is the first remaining free candidate. Reserving
    # "01" here, colliding with the re-paired blind's own individual
    # command enum, is exactly the failure this test is written to catch.
    assert result["data"][CONF_GROUP_ENUM] == "02"
    assert re_paired_a.subentry_id not in entry.subentries
    assert blind_c.subentry_id not in entry.subentries


async def test_group_flow_teach_timeout_allows_retry_on_the_same_member(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teach attempt that times out (pair_device_and_wait() returning
    None, with no disconnect involved) redisplays the SAME member's
    `teach` form with `group_teach_timeout`, rather than aborting the
    whole flow - see the class docstring in config_flow.py for why
    retrying in place matters once more than one member is involved.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )
    mock = AsyncMock(side_effect=[None, (_HUB_ID, "01")])
    monkeypatch.setattr(connected_api, "pair_device_and_wait", mock)

    result = await _start_create(hass, entry, name="Küche")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={CONF_GROUP_MEMBERS: [blind_a.subentry_id, blind_b.subentry_id]},
    )
    assert result["step_id"] == "teach"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "teach"
    assert result["errors"] == {"base": "group_teach_timeout"}
    # Still the first member - a timeout must not silently advance to the
    # next one.
    assert _member_name(result) == "Küchenrolladen 2"

    # Retrying succeeds and the flow continues normally from there.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "teach"
    assert _member_name(result) == "Küchenrolladen 3"


async def test_group_flow_teach_interrupted_by_disconnect_aborts(
    hass: HomeAssistant,
    connected_api: SchellenbergUsbApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hub reload/unload racing this flow's own teach attempt
    (api.pairing_interrupted_by_disconnect) aborts outright - unlike an
    ordinary timeout - since the entry/runtime_data this flow is holding
    onto may no longer be valid to keep using, the same reasoning an
    individual blind's own pairing step already applies.
    """
    entry = _build_hub_entry(hass, connected_api)
    blind_a = _add_blind(
        hass, entry, device_id="7953A7", device_enum="33", title="Küchenrolladen 2"
    )
    blind_b = _add_blind(
        hass, entry, device_id="7953A7", device_enum="53", title="Küchenrolladen 3"
    )

    async def _interrupted(device_enum: str | None = None) -> None:
        connected_api._pairing_interrupted_by_disconnect = True
        return None

    monkeypatch.setattr(connected_api, "pair_device_and_wait", _interrupted)

    result = await _start_create(hass, entry, name="Küche")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        user_input={CONF_GROUP_MEMBERS: [blind_a.subentry_id, blind_b.subentry_id]},
    )
    assert result["step_id"] == "teach"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input={}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "pairing_interrupted_by_disconnect"
