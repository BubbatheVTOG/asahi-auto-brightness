# Maintaining Asahi Auto-Brightness

`auto-brightness` is the Python daemon. Keep control math deterministic and separate from sysfs I/O. `auto-brightness.service` is the systemd user unit; the copy in the checkout is not the installed daemon.

## Control invariants

- **Learning chooses a target.** Use `LUX_CURVE` before learning. Treat 0 lux as valid and merge manual adjustments at similar lux (20%, with a 1-lux minimum). Build a continuous, nondecreasing curve with monotone cubic interpolation in `log(1 + lux)`. Resolve conflicting points when building the effective curve without rewriting the recorded preferences merely to make them monotone.
- **Settling chooses when to retarget.** Poll sysfs every 100 ms by default. Wait for abrupt light changes to settle before retargeting instead of following intermediate sensor readings.
- **Fading chooses how to reach the target.** Pace the transition for perceived brightness. Near the minimum, advance one raw backlight step at a time without getting stuck on quantization or crossing the target. Respect the floor and hardware maximum. Daemon writes and readback noise must not become learned manual adjustments.

## Validation

- Run `python3 tests/test_auto_brightness.py` from the repo root. Add deterministic regression coverage for changes to the curve, preference persistence, sensor settling, raw-step pacing, and manual-change detection as applicable. Include zero and low lux, conflicting preferences, and a large change in both directions.
- For an integration smoke test, follow the README's fake-sysfs recipe. Set both `ALS_SENSOR` and `ALS_BACKLIGHT`, use writable temporary files and a device basename that matches no real backlight or LED (the `brightnessctl` fallback uses that name), and isolate `XDG_STATE_HOME`.
- For changes to the visible response, use the README's real-hardware flashlight check on an Asahi laptop when available. Distinguish automated/fake-sysfs results from observations on real hardware. Do not deploy to `~/.local/bin` or restart the user's service without approval.

There is no project-specific agent skill yet; use this file and the README for maintenance guidance.
