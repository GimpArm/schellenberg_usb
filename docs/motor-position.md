# Motor-reported position ("sl" frames)

Some motors report their own position in `sl` frames. The integration uses
that report as the position source once the cover is at rest and keeps the
time-based estimate for everything else.

## Frame layout

`sl` + 4 hex prefix + 6 hex device ID + flag + position + direction + `00` +
trailing byte (22 characters in total).

- Flag: `60` or `61`.
- Position: hex `00`-`64`. `00` is fully open, `64` (100) is fully closed.
  Home Assistant uses the opposite scale, so the cover applies `100 - position`.
- Direction: `00` stopped, `01` opening, `02` closing.
- Fixed byte: `00`.
- Trailing byte: varies by +-1 between otherwise identical frames and stays in
  a narrow band per motor, so it looks like a signal strength value. It is not
  a checksum and is ignored.

## Validation

`parse_motor_position_frame()` in `api.py` accepts a frame only if the length,
flag, direction, fixed byte and position range all match. Anything else is
dropped and the estimate stays in charge.

## Behavior

- Only reports with direction `00` (stopped) are applied, and only while the
  cover itself is not moving. While moving, the estimate is used.
- Frames are matched to a cover by its primary status device ID.
- Lost frames just mean no confirmation for that cycle; the estimate remains.
- Diagnostics show the status `confirmed via sl frame` for such updates, and
  the `position_source` attribute is `motor` instead of `estimated`.
