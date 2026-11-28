# Asahi Auto-Brightness

Automatic display brightness based on the ambient light sensor (ALS) for Apple Silicon laptops running [Asahi Linux](https://asahilinux.org/).

> **Fork note:** this fork makes three changes against upstream:
> 1. **Backend:** KDE's ScreenBrightness D-Bus API → plain sysfs (direct writes, with `brightnessctl` fallback), so it works on non-KDE desktops (e.g. Hyprland) with no KDE dependencies.
> 2. **Control loop:** fixed 50-units-per-250ms ramp → first-order proportional controller (EWMA-smoothed lux, proportional step, clamped, with deadband), so it tracks ambient changes in ~1–2 s with no overshoot. **0 lux is a valid dark reading** and the curve maps it to the floor brightness; manual brightness changes set a relative preference instead of pausing auto-brightness.
> 3. **Refactor & tests:** tuning constants live in an immutable `Config` dataclass and all control math is pure, with deterministic tests in `tests/`.
>
> Upstream targets KDE Plasma 6+ on the fixed-step ramp.

Works with the **VD6286** ALS sensor found in M2 MacBook Air (13" and 15") and other Apple Silicon laptops, driven by the `aop_als` kernel module from the [Asahi fairydust](https://github.com/AsahiLinux/linux/tree/fairydust) kernel.

## How It Works

```
VD6286 sensor → aop_als kernel module → IIO sysfs
    → auto-brightness daemon (reads lux from IIO sysfs)
    → /sys/class/backlight/<device>/brightness (brightnessctl fallback)
```

The daemon reads lux directly from the IIO sensor sysfs node, smooths it with an EWMA, maps it to a target brightness through a piecewise-linear curve, and drives the backlight with a proportional step each 100 ms tick. Writes go straight to the backlight sysfs node when permitted, otherwise via `brightnessctl -d <device>` (explicit device selection so the right backlight is addressed).

Key features (inspired by [macbook-ambient-sensor](https://github.com/juicecultus/macbook-ambient-sensor)):
- **Fast, smooth transitions** — proportional control (≈2s settle on full-scale changes), no visible stepping, no overshoot
- **Manual adjustments set a preference, not a pause** — turning the brightness up or down records an additive offset from the curve (bounded only to the output range, so any setting is respected); ambient changes keep tracking along the curve, preserving your relative preference
- **0 lux is a valid dark reading** — the curve maps it to the floor; no special-cased zero-lux rejection
- **No desktop dependencies** — works on Hyprland and other non-KDE sessions
- **Minimum brightness floor** — prevents black screen
- **Auto-detects sensor** — IIO device number varies across reboots; found automatically

## Manual adjustments and preference tracking

Turning brightness up or down (brightness keys, a slider, or `brightnessctl`) does **not** pause auto-brightness. Instead the daemon records a **preference offset**: the difference between what you set and the curve's target for the current ambient light.

- The offset is **additive** to the curve target: `target = curve(lux) + pref_offset`, so when the room brightens or dims, brightness keeps tracking the curve *relative* to your preference. If you like the screen ~20% brighter than the curve at the current light level, you keep being ~20% brighter as the light changes.
- The offset is **bounded only to the output range** — it is clamped to ±100% of the normalized range, and the written brightness is then clamped to `[floor, NORM_MAX]`. There is no artificial cap that would gradually undo an extreme manual setting: whatever you choose is respected, with only the floor/max output clamp applied. A manual adjustment to the floor in a bright room, or to maximum in a dim room, is held (the auto target saturates at the floor/max and resumes tracking the curve relative to your preference once ambient moves away from the saturation point).
- The offset lives in **memory only** — it is not persisted to disk. Restarting the daemon resets it.
- On **startup**, before the first valid lux sample, the daemon **anchors** the offset to your current backlight brightness (it reads the live brightness and the curve's target at the first lux sample and sets `pref_offset = current - curve_target`). This means restarting the daemon never immediately changes your last brightness: your screen stays where it was, and only subsequent ambient changes move it, continuing to track the curve relative to that anchored preference. Because the anchor is unbounded, a restart at an extreme brightness (e.g. at the floor) is preserved too — the floor/max output clamp only ever applies to the *written* value, never to the stored offset.

User adjustments are detected every tick (during ramps and while parked) by comparing the **raw** live backlight against the raw value of the daemon's last successful write. The user is assumed to have adjusted brightness only when the raw reading differs by `>= manual_raw_delta` raw steps (default 2). A single raw step — the rounding of the daemon's own write, or readback jitter — is not flagged, so the daemon's own writes are never mistaken for manual input, and a one-raw-step manual nudge is still absorbed by the auto loop rather than ignored. This makes the detection independent of `max_raw` (no fixed normalized-unit threshold): it scales correctly across devices.

## Zero lux

A 0 lux reading is treated as a valid dark reading, not a sensor error. The `LUX_CURVE` maps 0 lux to 2% brightness (the floor), so in the dark the screen dims to the floor — relative to any preference offset you've set (e.g. +500 over the curve lands at `clamp(200 + 500, floor, NORM_MAX)` = 700 in the dark). A sensor that is stuck at zero (for example, a missing calibration file) therefore holds the screen at the floor (or floor + preference) in the dark — it does not drive the screen black, and it does not pause auto-brightness. See [Troubleshooting](#troubleshooting) for the stuck-at-zero case.

## Prerequisites

- **Kernel**: Asahi fairydust branch with `CONFIG_IIO_AOP_SENSOR_ALS=m`
- **Firmware**: `apple/aop-als-cal.bin` in `/lib/firmware/` (see [Extracting Calibration](#extracting-calibration-data))
- **Packages**: none beyond Python 3 (`brightnessctl` recommended)
- **Desktop**: any DE/WM with a backlight device (tested on Hyprland); `brightnessctl` installed

## Installation

### 1. Extract ALS calibration from macOS

Boot into macOS and capture the ioreg dump:

```bash
ioreg -l -a > ioreg-full.xml
```

Copy `ioreg-full.xml` to your Linux system, then extract the calibration:

```bash
python3 extract-als-cal.py ioreg-full.xml
sudo cp aop-als-cal.bin /lib/firmware/apple/aop-als-cal.bin
sudo dracut --force --kver $(uname -r)
```

### 2. Install the auto-brightness daemon

```bash
# Install the script
mkdir -p ~/.local/bin
cp auto-brightness ~/.local/bin/auto-brightness
chmod +x ~/.local/bin/auto-brightness

# Install the systemd user service
mkdir -p ~/.config/systemd/user
cp auto-brightness.service ~/.config/systemd/user/auto-brightness.service
systemctl --user daemon-reload
systemctl --user enable --now auto-brightness.service
```

### 3. Reboot

After reboot, verify:

```bash
# ALS sensor is active (device number may vary)
cat /sys/bus/iio/devices/iio:device*/in_illuminance_input

# Daemon is running
systemctl --user status auto-brightness
```

## Extracting Calibration Data

The ALS sensor requires factory calibration data from macOS. The `extract-als-cal.py` script parses a macOS `ioreg -l -a` XML dump and extracts the `CalibrationData` blob from the `AppleSPUVD6286` node.

**Without this calibration file, the ALS sensor will report 0 lux.**

The calibration data is device-specific (per-unit factory calibration), so you must extract it from your own machine's macOS installation.

## Desktop Integration

The daemon sets brightness directly on the `apple-panel-bl` (or first available) backlight sysfs device, via sysfs writes or `brightnessctl -d <device>`. Manual brightness changes (e.g. brightness keys bound to `brightnessctl`) are detected by comparing the current value against the daemon's last successful write; auto-brightness then records the difference as a preference offset and continues tracking the curve relative to that preference.

No KDE components or D-Bus APIs are required.

## Customizing the Brightness Curve

Edit the `LUX_CURVE` table in `auto-brightness`. Values are percentages of the normalized brightness range (0–10000):

```python
LUX_CURVE = (
    (0,     2),    # 0 lux    →  2% brightness
    (1,     3),    # 1 lux    →  3% brightness
    (5,     6),    # 5 lux    →  6% brightness
    (20,   12),    # 20 lux   → 12% brightness
    (50,   24),    # 50 lux   → 24% brightness
    (100,  40),    # 100 lux  → 40% brightness
    (200,  60),    # 200 lux  → 60% brightness
    (400,  80),    # 400 lux  → 80% brightness
    (700,  92),    # 700 lux  → 92% brightness
    (1000, 100),   # 1000+ lux → 100% brightness
)
```

Values are linearly interpolated between points.

## Development

Deterministic tests for the pure control core (no framework, no hardware):

```bash
python3 tests/test_auto_brightness.py
```

(also pytest-compatible, if installed). End-to-end behavior can be exercised against a fake sensor and backlight without touching the real one:

```bash
mkdir -p /tmp/abtest/bl
echo 460 > /tmp/abtest/als
echo 300 > /tmp/abtest/bl/brightness
echo 509 > /tmp/abtest/bl/max_brightness
ALS_SENSOR=/tmp/abtest/als ALS_BACKLIGHT=/tmp/abtest/bl ./auto-brightness --debug
```

Then rewrite `/tmp/abtest/als` or `/tmp/abtest/bl/brightness` (simulating user input) and watch the daemon respond.

## Tuning Parameters

All tuning lives in the frozen `Config` dataclass. The first three are overridable via environment.

| `Config` field | Default | Override | Description |
|----------------|---------|----------|-------------|
| `poll` | 0.1s | `AB_POLL` | How often to read the sensor |
| `gain` | 0.35 | `AB_GAIN` | Proportional gain per tick (fraction of error) |
| `ema` | 0.35 | `AB_EMA` | EWMA weight for new lux samples |
| `max_step` | 800 | — | Max change per tick (8% of range) |
| `deadband` | 10 | — | No write when within this of the target |
| `floor` | 200 | — | Floor brightness (units out of 10000) |
| `manual_raw_delta` | 2 | — | Raw steps the live backlight must differ from the daemon's last write to count as user input (≥2 avoids quantization noise; one raw step is not flagged) |

The preference offset is clamped to ±`NORM_MAX` (the full normalized range) and is not separately configurable; the written brightness is then clamped to `[floor, NORM_MAX]`.

## Tested Hardware

- This fork: MacBook Air 13" M2 (J413) — VD6286 sensor, Fedora Asahi Remix 45, Hyprland
- MacBook Air 15" M2 (J415) — VD6286 sensor, Asahi Fedora 42, KDE 6.6 (upstream)

## Troubleshooting

**Brightness stays at the floor and the room is dark**: the ALS is reading 0 lux. This is a valid dark reading — the curve maps 0 lux to the floor (2%). If the room is genuinely dark, this is correct. If the room is lit, the sensor is stuck at zero, usually a missing or wrong calibration file. Re-extract from macOS (see [Extracting Calibration Data](#extracting-calibration-data)).

**Daemon crash-loops after reboot**: The IIO device number may change. The daemon auto-detects it, but if the `aop_als` module loads late, the daemon will retry every 5 seconds (`Restart=always`).

**Brightness doesn't change**: Check `systemctl --user status auto-brightness` and `journalctl --user -u auto-brightness` for errors.

**Restarting the daemon changed my brightness**: It should not. On startup the daemon anchors its preference offset to your current backlight so the first auto tick targets (approximately) your current brightness; only subsequent ambient changes move it. If you see an immediate jump on restart, check that the sensor is reporting a valid lux value at startup.

## License

MIT
