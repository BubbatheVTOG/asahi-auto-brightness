# Maintaining Asahi Auto-Brightness

`auto-brightness` is the Python daemon (standard library only). Keep control math deterministic and separate from sysfs I/O. `auto-brightness.service` is the systemd user unit; the copy in the checkout is not the installed daemon.

For debugging and reproducing behaviour, use the skill in `.agents/skills/auto-brightness/SKILL.md`.

## Control invariants

- **Tracking decides which light level the screen is set for.** Changes within the noise band (2 lux or 10%) count only if the reading holds still; larger ones must settle briefly, and cannot be postponed forever by a light that never settles. 0 lux is reached only by holding still, so 0/1 flicker is never darkness.
- **Learning chooses a target.** With no lessons the curve is exactly `LUX_CURVE`. Lessons stretch it near the light level they were taught in; a lesson that agrees with the default changes nothing. The curve never decreases as lux rises, the newest lesson is exact, and resolving conflicts never rewrites recorded lessons. Darkness (0 lux) only merges with itself.
- **Your adjustment stands.** After a manual change, small light changes are ignored until a large one. Daemon writes, readback noise and brightness changes made while idle-dimmed must not become lessons.
- **Fading chooses how to reach the target.** Pace the transition for perceived brightness. Near the minimum, advance one raw backlight step at a time without crossing the target. Respect the floor and hardware maximum.
- **Failures stay quiet and recoverable.** Back off after failed writes, log sparingly, and keep trying sysfs.
- **Everything is explainable.** A new reason for moving or holding the screen belongs in the event log and in `status`.

## Validation

- Run `python3 tests/test_auto_brightness.py` from the repo root. Add deterministic regression coverage for changes to tracking, the curve, persistence, raw-step pacing, manual detection and dimming. Include zero and low lux, conflicting lessons, and a large change in both directions.
- Reproduce behaviour with `./auto-brightness simulate`. For an integration smoke test, follow the README's fake-sysfs recipe. Set both `ALS_SENSOR` and `ALS_BACKLIGHT`, use a device basename that matches no real backlight or LED (the `brightnessctl` fallback uses that name), and isolate `XDG_STATE_HOME` and `XDG_RUNTIME_DIR`.
- For changes to the visible response, check real hardware when available: in steady dim light, shine a flashlight at the sensor, hold it, then remove it. The panel should fade up and back down without chasing intermediate readings or jumping near the floor. Distinguish simulated results from observations on real hardware.
- `docs/how-it-works.png` states timing and noise numbers. When they change, regenerate it from `docs/how-it-works.prompt.txt` and check every label. The same goes for `docs/brightness-curve.png` and the curve.
- `third_party/` holds verbatim upstream copies; do not edit them.
- `calibration/` is one laptop's factory data; keep it byte-identical. Never add the installer's `HmCA-*` file: it identifies the machine.
- Do not deploy to `~/.local/bin` or restart the user's service without approval. Where the installed command runs this checkout, edits go live at the next restart: work on a copy until tests pass.
