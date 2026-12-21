# Motor-reported position ("sl" frames)

Some motors report their own position in `sl` frames. This is a separate,
longer frame from the shorter `sl` pairing/list response `api.py` already
parsed before this feature existed (format `sl00BEXXXXXX`), and a wholly
different, position-less frame from the `ss` status frame this project's own
reverse-engineered hardware (device class `1F82`) sends instead - see
`_handle_message()`'s own comment on that frame's layout in `api.py`
(its trailing bytes have never been conclusively reverse-engineered, but
are not position). Not every device sends
`sl` position reports; one that never does simply never triggers this
feature, and the existing time-based estimate stays in charge exactly as it
always has.

The integration uses an `sl` report as the position source once the cover is
at rest, and keeps the time-based estimate for everything else.

## Frame layout

`sl` + 4 hex prefix + 6 hex device ID + flag + position + direction + `00` +
trailing byte (22 characters in total).

- Flag: `60` or `61`.
- Position: hex `00`-`64`. `00` is fully open, `64` (100) is fully closed.
  Home Assistant uses the opposite scale, so the cover applies `100 - position`.
- Direction: `00` stopped, `01` opening, `02` closing.
- Fixed byte: `00`.
- Trailing byte: varies by +-1 between otherwise identical frames and stays in
  a narrow band per motor, so it looks like a signal strength value (see
  [issue #113](https://github.com/GimpArm/schellenberg_usb/issues/113)). It is
  not a checksum and is never validated.

## Validation

`parse_motor_position_frame()` in `api.py` accepts a frame only if the length,
flag, direction, fixed byte, and position range all match. Anything else -
including the shorter pairing/list response above, which is a structural
prefix of a real position frame but always shorter than 22 characters -
returns `None` and is dropped.

## Behavior

- Only reports with direction `00` (stopped) are applied, and only while the
  cover itself is not moving *and* has no move still in progress - this
  checks `self._move_start_time` as well as `self._attr_is_opening`/
  `_is_closing`, not just the latter two, so a stray report arriving during
  an internal phase change mid-move (a resend, or between the two legs of a
  `set_cover_position` move) cannot be mistaken for that move's own end.
  Applying one wrongly there was observed to make some covers' own
  auto-stop-at-target logic stop early, since it would then count from a
  stale, pre-move baseline instead of the move actually in progress.
- A report confirming the exact same resting position as the last motor
  report already applied is skipped entirely (no second
  `async_write_ha_state()`/diagnostics entry), since motors are observed to
  resend their own `sl` frame for the same resting position more than once.
  Writing state again for genuinely the same confirmation would otherwise
  create a second, practically simultaneous dashboard/history entry for what
  is really one physical event. The *first* confirmation after a move is
  never skipped this way, even if it happens to match what the estimate
  already predicted - the position *source* visibly changing from estimated
  to confirmed is still worth recording once.
- Frames are matched to a cover by its primary status device ID alone (no
  enum - a position report carries no channel of its own, unlike an `ss`
  status frame).
- Lost frames just mean no confirmation for that cycle; the estimate remains.
- Diagnostics show the status `confirmed via sl frame` for such updates, and
  `self._position_source_kind` becomes `"motor report"` rather than whatever
  it held before (for example `"HA command"` or `"startup default"` - never
  literally `"estimated"`, which is the separate `status` field's own value
  for a plain elapsed-time estimate, not `self._position_source_kind`'s).
