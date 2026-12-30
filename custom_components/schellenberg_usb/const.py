"""Constants for the Schellenberg USB integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import Platform

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .api import SchellenbergUsbApi

# The domain of your integration. Should be unique.
DOMAIN = "schellenberg_usb"

# Type alias for config entry with runtime data
#
# NOTE: the `type X = Y` syntax below is a PEP 695 type alias statement,
# available only on Python 3.12+ (it raises SyntaxError on 3.11 and
# earlier). Home Assistant's own minimum supported Python version already
# satisfies this, but it means this file (and identities.py /
# options_flow_calibration.py, which use the same syntax) cannot be
# parsed or imported by a 3.11 interpreter, e.g. in a dev/test tool that
# pins an older Python.
type SchellenbergConfigEntry = ConfigEntry[SchellenbergUsbApi]

# Platforms this hub forwards entity setup to. Platform is a StrEnum, so
# each member still compares/hashes equal to its plain string value
# ("cover", "sensor", "switch") for any existing code or test that checks
# membership that way.
PLATFORMS = [Platform.COVER, Platform.SENSOR, Platform.SWITCH]

# Subentry types
SUBENTRY_TYPE_HUB = "hub"
SUBENTRY_TYPE_BLIND = "blind"
# A group cover - one entity that sends a single RF command to move
# several already-paired shutters at once, via a shared (device_id, enum)
# channel this integration's own teach flow (SchellenbergGroupSubentryFlow
# in config_flow.py) teaches directly to their motors as an extra remote
# channel, shaped like - but independent of - a Schellenberg remote's own
# physical "group key" (see GimpArm/schellenberg_usb#117 and that flow's
# own docstring for the full redesign history).
# Deliberately a second, separate subentry type rather than a variant of
# SUBENTRY_TYPE_BLIND: a group cover has no calibration, no travel-time
# tracking, and no position of its own (see cover.py's SchellenbergGroupCover),
# none of which SchellenbergPairingSubentryFlow's own much larger flow is
# built to skip.
SUBENTRY_TYPE_GROUP = "group"

# Configuration keys
CONF_SERIAL_PORT = "serial_port"
CONF_BLIND_ID = "blind_id"
CONF_DEVICE_NAME = "device_name"
CONF_DEVICE_ENUM = "device_enum"
CONF_COMMAND_DEVICE_ID = "command_device_id"
CONF_COMMAND_ENUM = "command_enum"
CONF_STATUS_DEVICE_ID = "status_device_id"
CONF_STATUS_ENUM = "status_enum"
CONF_SECONDARY_STATUS_IDENTITIES = "secondary_status_identities"
CONF_STATUS_IDENTITY_SOURCE = "status_identity_source"
CONF_LAST_CALIBRATION = "last_calibration"
# SUBENTRY_TYPE_GROUP's own subentry data keys - see
# SchellenbergGroupSubentryFlow.async_step_user() (config_flow.py) and
# SchellenbergGroupCover (cover.py).
CONF_GROUP_NAME = "group_name"
# Each entry is a blind subentry's own subentry_id - not a (device_id,
# enum) identity - chosen so this list would survive a member being
# re-paired onto a different RF channel later, the same way a blind's own
# unique_id already does (see cover.py's async_setup_entry() and its
# legacy-unique_id migration, which keys a blind's entity identity off its
# stable blind_id/subentry_id rather than its current RF device_id/enum).
# That benefit no longer applies in practice: SchellenbergGroupSubentryFlow.
# async_step_members() (config_flow.py) removes each selected member's own
# blind subentry the moment it joins a group, so every id saved here stops
# resolving to anything live from that point on - an opaque historical
# record on its own. CONF_GROUP_MEMBER_NAMES just below exists specifically
# to keep that record human-readable despite that; diagnostics.py's own
# group diagnostics reads both together.
CONF_GROUP_MEMBERS = "group_members"
# Each selected member's own subentry title, captured by async_step_members()
# into self._teach_member_names (see that method's own docstring for why -
# the same capture async_step_teach() already relies on to name a motor
# whose subentry is already gone) and persisted here by _finish() under the
# same subentry_id key CONF_GROUP_MEMBERS uses, purely so diagnostics.py's
# own group diagnostics can still show a meaningful name once that subentry
# no longer exists to look its title up from. Never read back live for any
# other reason - same inert category as CONF_GROUP_MEMBERS itself. May be
# missing an entry for a given member id in the same rare external-deletion
# race CONF_GROUP_MEMBERS's own consumers already tolerate (see
# async_step_teach()'s own docstring) - diagnostics.py's own group
# diagnostics falls back to None for that member's name rather than raising
# or hiding the member (see _group_diagnostics()'s own docstring).
CONF_GROUP_MEMBER_NAMES = "group_member_names"
CONF_GROUP_DEVICE_ID = "group_device_id"
CONF_GROUP_ENUM = "group_enum"
STATUS_IDENTITY_SOURCE_CALIBRATION = "calibration"
STATUS_IDENTITY_SOURCE_REMOTE_DISCOVERY = "remote_discovery"
STATUS_IDENTITY_SOURCE_MANUAL = "manual"
STATUS_IDENTITY_SOURCE_UNKNOWN = "unknown"
CONF_INVERT_DIRECTION = "invert_direction"
CONF_COMMAND = "command"
CONF_ENUM = "enum"
CONF_CONFIG_ENTRY_ID = "config_entry_id"
# Form field keys for the manual/edit config-subentry steps only. The values
# entered under these keys are converted to float seconds and stored under
# the *different* keys CONF_OPEN_TIME / CONF_CLOSE_TIME below (defined near
# the other calibration constants) once they land in subentry.data - the
# "_SECONDS" suffix marks these as the schema/form field names, not the
# storage keys. Kept separate rather than merged into a single constant
# because the manual/edit forms and the calibration flow serialize the same
# quantity slightly differently; see cover.py and options_flow_calibration.py
# for the read side.
CONF_OPEN_TIME_SECONDS = "open_time_seconds"
CONF_CLOSE_TIME_SECONDS = "close_time_seconds"

# Device commands (Schellenberg protocol) - for controlling devices
CMD_STOP = "00"  # 0x00 - Stop
CMD_UP = "01"  # 0x01 - Up
CMD_DOWN = "02"  # 0x02 - Down
CMD_ALLOW_PAIRING = "40"  # 0x40 - Allow Pairing (make device listen to new remote)
CMD_PAIR = "60"  # 0x60 - Pair with device / Change rotation direction


def resolve_direction_command(logical_direction: str, invert_direction: bool) -> str:
    """Return the physical CMD_UP/CMD_DOWN byte for one logical direction.

    "open" normally sends CMD_UP and "close" normally sends CMD_DOWN; a
    device whose CONF_INVERT_DIRECTION flag is set gets the opposite byte
    for each, since its motor is wired/oriented so that "up" on the wire
    drives it closed instead of open. Centralizes a mapping that used to be
    reimplemented independently at five call sites (cover.py's
    async_open_cover/async_close_cover, and config_flow.py's test_motor,
    _async_developer_command, and teach_motor steps) so a future change
    only has to happen once, instead of risking the sites drifting out of
    sync with each other.
    """
    if logical_direction == "open":
        return CMD_DOWN if invert_direction else CMD_UP
    if logical_direction == "close":
        return CMD_UP if invert_direction else CMD_DOWN
    raise ValueError(f"Unknown logical direction: {logical_direction!r}")


# Motor events from stick (same as some commands)
EVENT_STARTED_MOVING_UP = "01"
EVENT_STARTED_MOVING_DOWN = "02"
EVENT_STOPPED = "00"

# USB Stick system commands (prefixed with !)
CMD_VERIFY = "!?"  # Get version and current mode

# USB Stick lowercase commands (for various functions)
CMD_LED_ON = "so+"  # Turn LED on
CMD_LED_OFF = "so-"  # Turn LED off
CMD_GET_DEVICE_ID = "sr"  # Get device ID
CMD_GET_PARAM_P = "sp"  # Get parameters P

# Command prefixes
CMD_TRANSMIT = "ss"  # Schellenberg transmit prefix for device commands

# Dispatcher signals
SIGNAL_DEVICE_EVENT = f"{DOMAIN}_device_event"
# Broadcast for every incoming "ss" frame while a status-frame capture
# window is open (calibration, remote-status discovery, teach_motor),
# regardless of which (device_id, enum) identity the frame itself
# carries. The capture window exists precisely because the device being
# calibrated/taught may not yet have a confirmed status identity, and
# that status identity can differ from the command/pairing identity
# learned during pairing (see README.md's "Advanced protocol notes").
# SIGNAL_DEVICE_EVENT above is keyed to one specific identity and
# therefore never fires for such a device; this capture-wide signal is
# the fallback that lets options_flow_calibration.py's movement-wait
# listeners still see the device's real status frames during that
# single active capture window. Carries both device_id and enum (not
# device_id alone) so a listener can exclude another, already-paired
# blind's own confirmed identity without also excluding this blind's
# own frames merely because a multi-channel remote's shared sender ID
# equals that other blind's device_id on a different channel.
SIGNAL_DEVICE_EVENT_CAPTURE = f"{DOMAIN}_device_event_capture"
SIGNAL_STICK_STATUS_UPDATED = f"{DOMAIN}_stick_status_updated"
SIGNAL_CALIBRATION_COMPLETED = f"{DOMAIN}_calibration_completed"
SIGNAL_MANUAL_POSITION_SYNC = f"{DOMAIN}_manual_position_sync"
# Broadcast for a validated "sl" motor position report (see api.py's own
# parse_motor_position_frame() and cover.py's _handle_motor_position()),
# keyed by status device_id the same way SIGNAL_MANUAL_POSITION_SYNC is -
# "sl" frames are a distinct, separate feature from the pairing/list "sl"
# response api.py already parsed before this (see that frame's own
# handling, right next to this one) and from "ss" status frames; not
# every device sends them (see docs/motor-position.md).
SIGNAL_MOTOR_POSITION = f"{DOMAIN}_motor_position"
# Broadcast when an incoming "ss" frame is recognized as a group-key
# press (see api.py's _find_group_registrations()) rather than an exact
# (device_id, enum) match: a Schellenberg remote's group key reuses the
# remote's own sender device_id with a different enum - the channel
# enum's high nibble cleared (e.g. 0x23/0x33 -> 0x03), confirmed on two
# independent real remotes (see GimpArm/schellenberg_usb#117) - to move
# every motor taught to that remote with one RF frame. Keyed by each
# matching cover's own registered (device_id, enum) identity, exactly
# like SIGNAL_DEVICE_EVENT, so cover.py can route it to whichever
# handler a direct, non-group frame on that same identity would use:
# _handle_event() - full position tracking, same as a direct primary
# frame gets - when the matched identity is this cover's own primary
# one, _handle_secondary_activity() when it is a secondary one - not a
# uniformly more limited path, since a group-key press is always a
# cleanly decodable up/down/stop command and so takes that method's own
# full-tracking branch too, just labeled differently in diagnostics (see
# async_added_to_hass()'s own comment in cover.py for the full
# reasoning). Deliberately a separate signal from SIGNAL_DEVICE_EVENT,
# not a second subscription under the frame's own raw (device_id,
# group_enum) identity, so a group frame can never be misrouted to a
# cover's _handle_event() primary handler merely because that cover's
# own real enum happens to equal this remote's group enum.
SIGNAL_GROUP_DEVICE_EVENT = f"{DOMAIN}_group_device_event"
# Fired by __init__.py's _on_entry_updated() itself (not from config_flow.py)
# when a group subentry's CONF_GROUP_DEVICE_ID/CONF_GROUP_ENUM change, so the
# one live SchellenbergGroupCover entity for that subentry can update its
# cached identity without a full hub reload. Keyed by the changed subentry's
# subentry_id (payload: subentry_id, device_id, enum) rather than by RF
# identity like SIGNAL_DEVICE_EVENT/SIGNAL_CALIBRATION_COMPLETED are: those
# originate from the serial protocol layer, where the RF identity is all
# that is known, but this signal originates from a diff of config-flow
# subentry data, where the subentry_id is already on hand and lets the
# listening entity (which already stores its own `_subentry_id`) match by
# exact identity instead of re-deriving any device/command-identity
# fallback chain.
SIGNAL_GROUP_IDENTITY_UPDATED = f"{DOMAIN}_group_identity_updated"
# Fired by __init__.py's _on_entry_updated() itself (not from
# config_flow.py) when a blind subentry's CONF_INVERT_DIRECTION changes, so
# the one live SchellenbergCover entity for that subentry can update its
# cached invert flag without a full hub reload. Keyed by subentry_id
# (payload: subentry_id, invert_direction) for the same reason as
# SIGNAL_GROUP_IDENTITY_UPDATED above - the change originates from a
# config-flow subentry-data diff, not from the serial protocol layer, so
# subentry_id is both the natural key and already stored on the listening
# entity (`_config_subentry_id`).
SIGNAL_INVERT_DIRECTION_UPDATED = f"{DOMAIN}_invert_direction_updated"


# Services
SERVICE_TEST_COMMAND = "test_command"
TEST_COMMAND_DELAY = 0.75

# Measured on real hardware (t1-to-t0 across the stick's own transmit
# cycle): one open/close/stop frame consistently takes roughly 1.1-1.2s to
# transmit end to end.
#
# _async_position_update_loop() in cover.py (stop_lead_percent) is the one
# place this figure's start-side and stop-side roles both matter at once -
# see that call site's own comment for the full derivation. Summary: this
# same measured figure models both how long after accepting an open/close
# write the real motor takes to actually start moving (D_start) and how
# long after a stop command is actually issued the real motor takes to
# actually stop (D_stop). Uncontended, D_start and D_stop are equal and
# enter stop_lead_percent's own baseline with opposite sign, so they cancel
# out of it completely - this constant doesn't appear in that baseline at
# all any more. It still widens that same lead further when api.py's
# move_lock_busy reports contention, for the time this blind's own stop can
# additionally spend queued behind another blind's move/stop sharing the
# same transmit lock (D_stop grows under contention, D_start doesn't, so
# the cancellation above no longer holds).
#
# Kept as one named constant, rather than inline at each call site, since
# a real difference between D_start and D_stop has never been measured -
# splitting them would just be two names for one number.
STOP_COMMAND_LATENCY_SECONDS = 1.2

# Sanity ceiling on the latency-compensation lead that stop_lead_percent
# (in _async_position_update_loop() in cover.py) computes, expressed in
# the same percentage points as that lead. Not a tuned value, like the
# travel-time floor (0.1s) that same calculation's divisor already has.
# Real calibrated travel times stay well clear of it, so this is mainly a
# guard, in practice, against corrupt/legacy config data (a near-zero or
# wildly wrong travel time), same as the divisor floor above it, rather
# than something a real blind's own calibration is expected to approach.
# Binds hardest for a travel time so short or corrupted that the uncapped
# lead would run into the hundreds of percent, pushing the comparison it
# feeds so far past the valid 0-100 range that any position at all would
# satisfy "already there" the instant a move starts, regardless of how far
# from the real target it actually was - unlike that divisor floor, this
# has no matching ceiling at all otherwise.
MAX_STOP_LEAD_PERCENT = 50.0

# How many *additional* stop frames control_blind_stop() fires, as plain,
# best-effort control_blind() writes with no lock and no ack-wait of their
# own, once the primary, fully-serialized-and-acked stop above has already
# been accepted by the stick. Exists because "accepted by the stick" is as
# far as this integration can ever see: every transmit, stop included, is
# logged with motor_result=unknown, since the stick only confirms it put
# the frame on the air, never that the motor's receiver actually caught
# it - this protocol has no end-to-end delivery confirmation at all, only
# ever the one-hop stick ack already handled above. In most RF environments
# a single frame is enough; it is not enough in a strong-RF-interference
# environment, where a stop frame can go missing outright, with the blind
# riding on past its target all the way to its physical end stop. A second
# (or third) stop frame is harmless if the first one already landed - this
# blind is either already stopped, in which case another stop is a no-op
# exactly like a second press of a physical remote's own stop button, or a
# brand new move for the very same blind has started in the meantime, in
# which case that move's own retry loop (control_blind_with_retry()) is
# already serialized against this same _move_lock and simply queues behind
# these extra writes for the ~1-2 transmit cycles they take, rather than
# racing them. Kept to a small number of extra frames, not more, because
# each additional write still costs one more shared-transmitter slot that
# every other blind in the same batch is queued behind.
STOP_COMMAND_EXTRA_RESENDS = 2

# Storage key for a per-blind override of STOP_COMMAND_EXTRA_RESENDS above,
# read by cover.py from that blind's own subentry.data the same way it
# already reads CONF_OPEN_TIME/CONF_CLOSE_TIME, and passed from there into
# api.py's control_blind_stop()/_send_stop_resends_and_cleanup() instead of
# those functions reading the global constant directly. Absent entirely for
# any blind that has never set its own value, in which case cover.py falls
# back to STOP_COMMAND_EXTRA_RESENDS itself - see config_flow.py's edit-form
# default for the same fallback on the form side.
CONF_STOP_RESENDS = "stop_extra_resends"

# How long control_blind_stop() waits after its primary, acked stop before
# firing each of the extra resends above, so they do not immediately
# follow the first frame into what may be the same brief interference
# window that cost it. Not tied to STOP_COMMAND_LATENCY_SECONDS - that
# figure models a *delay already on the wire* (contention, transmit time),
# this is a deliberately-introduced gap on an otherwise-idle transmitter,
# a different thing being measured for a different reason. The resend's
# own distance cost scales with this delay (the blind travels further past
# where the primary stop already landed it before each extra frame goes
# out), a known, explicit trade-off against the benefit of giving a real
# confirmation echo more time to arrive first.
STOP_COMMAND_RESEND_DELAY_SECONDS = 0.9

# Storage key for a per-blind override of STOP_COMMAND_RESEND_DELAY_SECONDS
# above, read and threaded through exactly like CONF_STOP_RESENDS above -
# see that constant's own comment for the full mechanism. Absent for any
# blind that has never set its own value, in which case cover.py falls
# back to STOP_COMMAND_RESEND_DELAY_SECONDS itself, same as the resend
# count does for its own global constant.
CONF_STOP_RESEND_DELAY = "stop_resend_delay_seconds"

# Total time _async_position_update_loop()'s auto-stop-at-target branch
# keeps retrying control_blind_stop() for one target-reached episode
# before giving up and reporting the position as unknown instead of a
# stale number (see StopOutcome in api.py). This is deliberately much
# longer than api.py's own STOP_RETRY_BUDGET (8.0s), which only bounds
# one single call to control_blind_stop() - this constant bounds this
# loop calling it again, and again, once per ~0.2s tick, across however
# many of those single calls it takes. The two have different jobs:
# STOP_RETRY_BUDGET exists so a *manual* stop (async_stop_cover()) stays
# responsive for whoever just pressed it; this loop has no one waiting
# on it synchronously, so it can afford to keep trying for much longer
# before concluding the blind's own fate is genuinely unknown - most of
# what exhausts STOP_RETRY_BUDGET is lock/transmitter contention, not an
# actually-unreachable stick, so giving up after only one more short
# attempt would throw away a real answer a few seconds later would have
# given. Not unbounded either: nothing here can distinguish "still just
# contended" from "this blind stopped answering entirely", and an entity
# whose auto-stop never gives up looks, from the dashboard, exactly like
# one that is still confidently tracking a position it can no longer
# vouch for.
AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS = 30.0

# Hard ceiling on how long _async_position_update_loop() itself may run for
# one continuous tracking episode (captured once, when the loop's own task
# starts, and checked every ~0.2s tick) before it gives up entirely and
# reports the position as unknown.
#
# This is deliberately a different, *outer* bound from
# AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS above: that one only times the
# auto-stop-at-target branch's own retry-control_blind_stop() sub-loop,
# which is just one of several ways this same task can end a tracking
# episode (the others being a plain open/close reaching 0/100 with its
# full-travel resync cleared). This constant instead bounds the whole
# task, across every branch and however many times self._target_position is
# changed underneath it (a same-direction retarget keeps the same task
# running rather than starting a fresh one - see its own "continue" comment
# above), so a bug or a misconfigured travel time in any one branch cannot
# leave this task polling every 0.2s forever with the entity stuck
# reporting "opening"/"closing" and a position estimate nobody can still
# vouch for.
#
# Set well above anything this loop is expected to ever actually take: even
# DEFAULT_TRAVEL_TIME_SECONDS (60.0, a deliberately generous fallback for an
# un-calibrated blind) plus a full AUTO_STOP_CONFIRMATION_BACKSTOP_SECONDS
# retry budget on top only reaches 90s - a third below this. Ordinary
# operation should never come close to tripping this; it exists purely as
# a backstop of last resort for whatever interaction this module fails to
# anticipate.
POSITION_UPDATE_LOOP_TIMEOUT_SECONDS = 120.0

# Mirrors STOP_COMMAND_EXTRA_RESENDS, for the same reason, for a move
# (open/close) command instead of a stop: control_blind_with_retry() only
# ever retries while the *stick* reports busy/no-reply, so once the stick
# has accepted the write there is still exactly one frame standing between
# "accepted" and the motor actually receiving it - the same zero-end-to-
# end-confirmation gap STOP_COMMAND_EXTRA_RESENDS exists for, just on the
# move side rather than the stop side.
#
# Not quite as unconditionally safe as the stop side's resend, and worth
# being explicit about rather than silently assuming otherwise: a second
# "stop" is always a no-op if the first already landed, but a second,
# identical "open"/"close" landing after a *different*, genuine command
# has since reached the motor - most plausibly a fast-following stop -
# would restart it briefly in the original direction, undoing that stop
# rather than merely repeating a no-op. This resend loop runs as a
# detached background task, so cancel_pending_move() (see its own
# docstring in api.py, not this module) is checked immediately before each write,
# skipping the resend rather than letting it undo a stop requested for
# this same device_id in the meantime - whether that stop is a brand new
# async_stop_cover() call, or the auto-stop-at-target branch of an
# earlier, still-live move this call's own write was only ever a
# redundant piggyback onto. See that check's own comment at its call site
# for why the stop side's resend does not need the same check.
#
# What that check cannot fully close is a stop that never goes through
# this integration's own command path at all - a physical remote, or the
# local buttons on an electric strap winder (a small motor retrofitted
# into the housing, with local up/down buttons in place of a hand crank).
# _apply_decoded_event()'s own STOPPED branch (cover.py) does call
# cancel_pending_move() for this too, once it decodes that stop's own
# echo - corrected here, found in review (D3): an earlier version of this
# comment claimed no such call exists for this case at all, which is not
# accurate. The residual gap is one of timing, not absence: unlike a stop
# issued through this integration's own control_blind_stop(), which calls
# cancel_pending_move() synchronously before ever writing and needs to
# acquire the lock, wait for the transmitter to go idle, write, and get
# acked (comfortably more than one full transmit cycle, ~1.1-1.2s per
# real logs), a physical stop's own cancellation only runs once its echo
# is actually decoded - strictly after the physical motor has already
# stopped - so it has no comparable timing floor to bound it by, and is
# not closed by anything in this module today. That residual window is
# the same kind of
# accepted, documented trade-off STOP_COMMAND_EXTRA_RESENDS's own resend
# already carries (there, colliding with a different blind's write; here,
# racing an externally-originated stop for this same blind) - not a defect
# introduced by adding this, just the same category of real-world
# RF/timing uncertainty this whole module already has to live with. The
# realistic alternative - going back to a single, unconfirmed frame -
# reintroduces the exact lost-command failure this resend exists to
# cover, the more frequent, better-evidenced risk of the two.
MOVE_COMMAND_EXTRA_RESENDS = 2

# Storage key for a per-blind override of MOVE_COMMAND_EXTRA_RESENDS above -
# mirrors CONF_STOP_RESENDS's own comment just above STOP_COMMAND_EXTRA_
# RESENDS, for the move side instead of the stop side.
CONF_MOVE_RESENDS = "move_extra_resends"

# How long control_blind_with_retry() waits after its primary, acked move
# write before firing each of the extra resends above - see
# STOP_COMMAND_RESEND_DELAY_SECONDS's own comment for why this is not
# tied to STOP_COMMAND_LATENCY_SECONDS, which applies here unchanged.
# Kept equal to STOP_COMMAND_RESEND_DELAY_SECONDS deliberately: both
# model the same kind of deliberately-introduced gap on an otherwise-idle
# transmitter. The previously-documented case this module cannot actually
# close - an externally-originated (physical remote/electric strap winder) stop
# racing this resend - widens proportionally with this delay, same
# trade-off as the stop side, accepted here the same way.
MOVE_COMMAND_RESEND_DELAY_SECONDS = 0.9

# Storage key for a per-blind override of MOVE_COMMAND_RESEND_DELAY_SECONDS
# above - mirrors CONF_STOP_RESEND_DELAY's own comment just above STOP_
# COMMAND_RESEND_DELAY_SECONDS, for the move side instead of the stop side.
CONF_MOVE_RESEND_DELAY = "move_resend_delay_seconds"

# How close cover.py's own elapsed-time position estimate must already be
# to the edge it was heading toward (0 for closing, 100 for opening) for a
# real STOPPED echo on an untargeted move (_handle_event()'s EVENT_STOPPED
# branch, self._target_position already None) to be treated as that move
# reaching its own physical end stop and snapped the rest of the way to
# the exact value, rather than left at the estimate as-is.
#
# An untargeted move - a paired remote, a wall switch, or an electric
# strap winder's own local buttons, or this integration's own
# async_open_cover()/async_close_cover() left to run to its natural end
# rather than a specific percentage (both leave self._target_position
# None and rely on the motor's own mechanical limit the same way an
# external press does, unlike set_cover_position(), which always sets an
# explicit target first) - has no intermediate target by definition, so it
# can only end one of two ways: the motor runs to its own mechanical
# limit, or something stops it part-way (most plausibly a deliberate press
# of the remote's own stop button, or - for a Home-Assistant-issued move -
# async_stop_cover(), which handles that case entirely on its own and
# never reaches this branch; see its own docstring). Nothing in the
# STOPPED echo itself says which of the two happened; position is the only
# signal available here. In practice, closing this way consistently lands
# the estimate at 2%, opening at 98%, never the exact 0/100 the motor
# physically reached - calibration's own travel_time is necessarily an
# approximation of a real motor's, and the two rarely agree to the second,
# so the *true* end stop almost never lines up with elapsed time crossing
# exactly 0/100.
#
# This used to also require the move to have *started* within this same
# tolerance of the opposite edge, to avoid silently overriding a
# deliberate near-edge stop via the remote's own stop button (nudging a
# blind open to a deliberately chosen 98%, say). Dropped for this branch
# specifically - found from a direct real-world report: driving an
# electric strap winder's own up button from 68% ran the motor to its
# actual physical end stop, but the dashboard settled at 98%, not 100%,
# since the move never started near the opposite edge at all. The extra
# condition turned out to protect against a scenario this branch can never
# actually see: every move reaching here is untargeted by definition, so
# nothing reaching it ever represents a deliberately chosen *arbitrary*
# percentage - that only exists via an explicit target (set_cover_
# position()) or a Home-Assistant-issued stop (async_stop_cover()), both
# of which take a different path and are unaffected by this constant's
# value here. async_stop_cover()'s own, separate snap-to-endstop check
# deliberately keeps the opposite-edge-start requirement for exactly this
# reason - see its own docstring - since a manual Stop press, a script, or
# an automation genuinely can mean "stop a few percent short of this edge
# on purpose", unlike anything reaching this branch.
#
# Kept comfortably above the reported 2% gap (with headroom for other
# blinds' own drift), while staying low enough that a move merely passing
# near an edge without actually reaching it - a deliberate stop chosen
# close to, but short of, full travel - stays rare enough not to matter in
# practice.
NEAR_END_STOP_SNAP_TOLERANCE_PERCENT = 5

# Device verification
VERIFY_TIMEOUT = 5  # seconds to wait for verification response
# Expected response format: RFTU_V20 F:20180510_DFBD B:1

# Pairing constants
PAIRING_TIMEOUT = 120  # seconds to wait for pairing response
PAIRING_DEVICE_ENUM_START = 0x10  # Start from 0x10 for new devices
# How long api.py's pairing-candidate handler waits, once it has seen a
# "weak" candidate, before accepting that candidate instead of continuing
# to wait for a stronger one.
#
# A pairing candidate is "weak" when its device_id is already known under
# a *different* enum (an already-paired remote or motor) - e.g. a
# CMD_PAIR/CMD_ALLOW_PAIRING frame on a not-yet-used channel of a remote
# that already controls other blinds. That pattern is genuinely ambiguous:
# it is exactly what the documented "teach onto an already-paired remote's
# channel" pairing technique produces (see config_flow.py's
# async_step_user() docstring) when the person deliberately programs a new
# channel on an existing remote - but it is equally what that same
# remote's own everyday, unrelated use (or incidental RF chatter near the
# end of its own program-mode cycle) produces while someone is pairing a
# *different*, brand-new motor directly. A device_id never seen under any
# enum before - or the motor's own "sl" list response, handled
# unconditionally - carries no such ambiguity and is still accepted the
# instant it arrives; only a weak candidate is held back.
#
# Found via a real pairing session where an existing, already-paired
# remote's own CMD_ALLOW_PAIRING (0x40) frame was accepted as the pairing
# candidate the instant pairing mode went live - the actual new motor's
# own "sl" response never arrived during that window at all, having
# already finished its brief announcement burst nearly 30 seconds before
# the pairing dialog was even submitted. See the "ss" frame handler in
# api.py's _handle_message() for where this grace window is applied.
PAIRING_WEAK_CANDIDATE_GRACE_SECONDS = 4
STATUS_DISCOVERY_TIMEOUT = 45  # seconds to capture original-remote frames
# A group's shared channel is now taught directly to each member motor by
# this stick (SchellenbergGroupSubentryFlow.async_step_teach(),
# config_flow.py), the same way an individual blind's own first pairing
# is - no separate capture timeout of its own: each per-member teach
# attempt reuses api.pair_device_and_wait()'s own PAIRING_TIMEOUT above.

# Calibration constants
#
# Shared by both of _wait_for_movement_start()'s uses in options_flow_
# calibration.py: waiting for the user's own manual open/close to register
# (no RF command is sent by this integration during calibration - see
# calibration_open_instruction/calibration_close_instruction's own strings)
# and, via _wait_for_stop_event()'s delegation to the same method, waiting
# for the matching stop afterward.
#
# A fresh pairing (CalibrationFlowHandler._create_subentry_after_calibration
# is True) gets an explicit choice - retry this same leg, or switch to
# manual time entry - the moment either wait in that leg times out, rather
# than only an on-screen error and an implicit "submit the form again"
# (see calibration_open_instruction/calibration_close_instruction's own
# comments in options_flow_calibration.py). That explicit menu, not this
# raw timeout value, is what actually distinguishes a genuine hang from a
# slow-but-fine wait for the person watching the wizard - so this constant
# is kept generous enough that an ordinary manual open/close under real RF
# interference finishes comfortably within it. Recalibrating an
# already-paired blind keeps the old error-and-resubmit behavior
# unchanged - that workflow already has its own direct manual-entry escape
# hatch one menu level up (reconfigure's own "edit" option), so adding a
# second one here would just be two routes to the same place.
CALIBRATION_TIMEOUT = 300

# How old the hub-wide status-frame capture buffer (api.py's
# start_status_frame_capture()/finish_status_frame_capture() - a single
# shared slot, since this integration listens through one USB stick) has
# to be, with no finish_status_frame_capture() ever called on it, before a
# *different* flow's own attempt to claim it is allowed to reclaim it
# instead of being refused outright.
#
# A flow that claims this buffer (CalibrationFlowHandler.
# _start_calibration_capture(), options_flow_calibration.py) and is then
# abandoned before its own _finish_calibration_capture() ever runs - the
# person closes the wizard, navigates away, or anything else removes the
# flow while it is sitting on a plain, un-awaited form between claiming the
# buffer and actually awaiting a movement/stop event - would otherwise leak
# it forever: nothing in Home Assistant's flow-removal path calls back into
# this integration to release it, and every later attempt would keep being
# refused with no way to tell a genuinely still-running capture apart from
# a permanently abandoned one. A capture past this age is assumed abandoned
# and is reclaimed instead of refused - see start_status_frame_capture()'s
# own comment in api.py.
#
# **Fixed:** this used to be its own, much smaller constant (120s), on the
# theory that it answers a different question from CALIBRATION_TIMEOUT
# above (how long a capture can sit unclaimed-but-open, not how long a
# single movement/stop wait within it may take). That theory missed that a
# single calibration leg awaits movement-start and then stop sequentially,
# each up to CALIBRATION_TIMEOUT on its own - so a genuinely still-running,
# not at all abandoned leg can legitimately keep this same capture open for
# close to 2 * CALIBRATION_TIMEOUT before its own _finish_calibration_
# capture() ever runs. With the old 120s value, a second flow's claim
# attempt could reclaim - and silently corrupt - a first flow's capture
# that was simply waiting on the person to operate the blind, well before
# it could honestly be called abandoned. Derived from CALIBRATION_TIMEOUT
# with a safety margin instead of a bare literal so the two can never
# drift back out of sync like this again.
STATUS_FRAME_CAPTURE_STALE_TIMEOUT_SECONDS = 2 * CALIBRATION_TIMEOUT + 60
# Fallback travel time (seconds) used whenever a blind has no calibrated/manual
# open or close time yet. Shared by cover.py (runtime default) and
# config_flow.py (form defaults shown before a blind has been calibrated) so
# both stay in sync instead of each hardcoding the same literal separately.
DEFAULT_TRAVEL_TIME_SECONDS = 60.0
# Storage keys actually persisted in subentry.data (see CONF_OPEN_TIME_SECONDS
# / CONF_CLOSE_TIME_SECONDS above for the corresponding form field keys).
CONF_OPEN_TIME = "open_time"  # Time it takes to open (up) in seconds
CONF_CLOSE_TIME = "close_time"  # Time it takes to close (down) in seconds
# The blind's actual physical position (0 closed / 100 open) once
# calibration - which lets the person choose whether open or close is
# driven first, see options_flow_calibration.py's calibration_initial_state
# step - has finished.
# Only ever 0 or 100: calibration always ends at whichever end stop the
# second/last leg drove to. Set on every subentry created by a fresh
# pairing regardless of which calibration_method_choice option was picked -
# a live calibration run sets it to the real ending position
# (options_flow_calibration.py), and the manual-entry route sets it
# directly from the person's own stated current position (_pending_data(),
# fed by async_step_manual_times()). cover.py falls back to 0 only when
# the key is absent entirely, which covers just blinds paired before this
# key existed in the first place.
CONF_INITIAL_POSITION = "initial_position"
# This blind's own continuously-updated backup of the last position this
# integration itself genuinely confirmed - a real RF-confirmed stop, a
# full-travel endstop estimate, or a completed calibration - independent
# of Home Assistant's own restore_state (see async_added_to_hass()'s own
# fallback chain in cover.py). Added after a brief Home Assistant Core
# restore_state regression made async_get_last_state() unreliable across
# a restart - see CHANGELOG.md's v1.6.0 entry for the corrected timeline.
# Deliberately never written by a Developer Tools manual position sync
# (cover.py's _handle_manual_position_sync(), via _record_position_
# update()'s own durable=False there) - an unverified manual correction
# must not durably override this backup the way it used to override
# CONF_INITIAL_POSITION above; see that call site's own comment.
CONF_LAST_CONFIRMED_POSITION = "last_confirmed_position"
# Legacy top-level command-device-ID key from before CONF_COMMAND_DEVICE_ID
# and the separate status identity existed. Despite living in this
# "calibration constants" block (for historical reasons), it is read as a
# fallback throughout config_flow.py and cover.py, not just during
# calibration - see e.g. cover.py's legacy_device_id handling.
CONF_DEVICE_ID = "device_id"
