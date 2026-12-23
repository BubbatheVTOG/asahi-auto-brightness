---
name: auto-brightness
description: Debug, tune or change the Asahi auto-brightness daemon in this repository. Use when screen brightness flickers, bounces, is too dim or bright, ignores brightness keys, does not follow the room, idle dimming misbehaves, or before editing the daemon.
---

# Debugging auto-brightness

Run commands from the repository root. `auto-brightness` on `PATH` works the same
as `./auto-brightness`.

## Start here (all read-only)

```bash
./auto-brightness status            # what the daemon sees and why; exit 1 = not running
./auto-brightness status --json     # the same, for parsing
journalctl --user -u auto-brightness -n 50 --no-pager
systemctl --user cat auto-brightness   # which file the service really runs
```

`status` shows: `doing` (why the screen is where it is), `light` (sensor reading
vs. the level the screen is set for), `screen`, `lessons`, the default and taught
curves, and recent events.

## Rules

- Ask the user before restarting the service, changing lessons, or changing the
  real backlight. `status` and `simulate` are always safe.
- If `ExecStart` leads to this checkout (directly or through a wrapper), edits go
  live at the next restart. Work on a copy until the tests pass.
- The running daemon keeps lessons in memory and will overwrite manual edits.
  Stop the service before touching `preferences.json`, and back it up first:
  `~/.local/state/asahi-auto-brightness/preferences.json`, a list of
  `[lux, brightness]` with brightness in 0..10000, newest last.

## How it decides

1. **Light level.** A change within 2 lux or 10% is noise, followed only if the
   reading holds perfectly still for 10 s. A larger change is followed after
   0.2 s (rising) or 0.5 s (falling), or after 3 s if it never settles. 0 lux is
   only reached through the 10 s rule.
2. **Target.** The default curve, stretched through the lessons. A lesson reaches
   about 1/8x to 8x its light level, further only as far as "the curve never
   decreases" forces it. Newest wins.
3. **Fade.** One raw step per tick in the dark, at most 10% per tick elsewhere.
4. **Your adjustment.** Raw brightness 4 or more steps from the daemon's last
   write, for 3 ticks (not counted until 3 s after a write), becomes a lesson.
   Small light changes are then ignored until a large one.
5. **Idle dim.** `dim` fades to at most 10%. Touching brightness while dimmed
   wakes the screen and teaches nothing.

Constants live in `Config` at the top of `auto-brightness`.

## Symptoms

| Symptom | What to check |
| --- | --- |
| Flickers or bounces | `debug on`, then compare `reading` with `level`. Swings wider than the noise band move the screen. |
| Too bright or too dim | `status`: compare the `yours %` and `default %` rows. One odd lesson can lift everything above it. |
| Brightness keys not remembered | Journal line `manual brightness change detected`. Changes under 4 raw steps are ignored. |
| Ignores the room | `doing` says why. A sensor stuck at 0 lux means missing calibration (see README). |
| `backlight writes are failing` | `ls -l /sys/class/backlight/*/brightness` should be group `video`, writable. `brightnessctl` needs an active login session. |
| No idle dim | hypridle must call `auto-brightness dim` / `undim`; `doing` shows `dimmed while idle`. |

## Debug logging

```bash
./auto-brightness debug on          # no restart needed
journalctl --user -u auto-brightness -f
./auto-brightness debug off
```

A line is printed whenever something changes:
`debug reading=<sensor> level=<set for> candidate=<settling> raw=<live> ours=<last write> brightness=<commanded> doing=<why>`

## Reproduce without hardware

```bash
./auto-brightness simulate "100:5,0/1@3:30,set=20,0:15"
```

Steps: `LUX:SECONDS`, `A/B@PERIOD:SECONDS` (flicker), `set=PERCENT` (you adjust),
`dim`, `undim`. It runs the real controller with the saved lessons, read-only.
Add `--no-lessons` for the default curve. For a whole-process test see the fake
sysfs recipe in the README.

## Changing the code

1. Reproduce with `simulate`.
2. Add a failing test in `tests/test_auto_brightness.py` (helpers: `rig`, `run`,
   `feed`).
3. Fix, then run `python3 tests/test_auto_brightness.py`.

Keep control functions pure; hardware and file access stay in `Hardware` and
`run`. Maintainer invariants are in `AGENTS.md`.
