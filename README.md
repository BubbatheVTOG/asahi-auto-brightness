# Asahi Auto-Brightness

Automatic display brightness based on the ambient light sensor (ALS) for Apple Silicon laptops running [Asahi Linux](https://asahilinux.org/).

> **Fork note:** this fork makes three changes against upstream:
> 1. **Backend:** KDE's ScreenBrightness D-Bus API → plain sysfs (direct writes, with `brightnessctl` fallback), so it works on non-KDE desktops (e.g. Hyprland) with no KDE dependencies.
> 2. **Control loop:** fixed 50-units-per-250ms ramp → first-order proportional controller (EWMA-smoothed lux, proportional step, clamped, with deadband), so it tracks ambient changes in ~1–2 s with no overshoot. Exact-zero lux samples are treated as sensor errors and never drive the backlight down.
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

The daemon reads lux directly from the IIO sensor sysfs node, smooths it with an EWMA, maps it to a target brightness through a piecewise-linear curve, and drives the backlight with a proportional step each 100 ms tick. Writes go straight to the backlight sysfs node when permitted, otherwise via `brightnessctl`.

Key features (inspired by [macbook-ambient-sensor](https://github.com/juicecultus/macbook-ambient-sensor)):
- **Fast, smooth transitions** — proportional control (≈2s settle on full-scale changes), no visible stepping, no overshoot
- **Sensor-glitch tolerant** — zero-lux reads (e.g. stuck VD6286) are ignored instead of dimming the screen
- **Manual override** — respects user slider changes until ambient light shifts by ≥75% (or ≥5 lux absolute in low light)
- **No desktop dependencies** — works on Hyprland and other non-KDE sessions
- **Minimum brightness floor** — prevents black screen
- **Auto-detects sensor** — IIO device number varies across reboots; found automatically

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

The daemon sets brightness directly on the `apple-panel-bl` (or first available) backlight sysfs device via `brightnessctl`. Manual brightness changes (e.g. brightness keys bound to `brightnessctl`) are detected by comparing the current value against the daemon's last write; auto-brightness then pauses until ambient light changes by ≥75% (or ≥5 lux absolute in low light).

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
| `override_delta` | 150 | — | External change (units) counted as user input |
| `resume_pct` | 75% | — | Lux change to resume after manual override |
| `resume_min_lux` | 5 | — | Minimum absolute lux change (low-light) |
| `zero_limit` | 20 | — | Consecutive zero samples (~2s) before holding |
| `zero_log_every` | 100 | — | Log sustained-zero status every N ticks |

## Tested Hardware

- This fork: MacBook Air 13" M2 (J413) — VD6286 sensor, Fedora Asahi Remix 45, Hyprland
- MacBook Air 15" M2 (J415) — VD6286 sensor, Asahi Fedora 42, KDE 6.6 (upstream)

## Troubleshooting

**Brightness never changes and the log says "sustained zero-lux"**: the ALS reports 0 — usually a missing or wrong calibration file. Re-extract from macOS (see [Extracting Calibration Data](#extracting-calibration-data)). Note: this fork treats zero-lux readings as sensor errors and *holds* brightness rather than dimming, so a bad calibration file means "no auto-adjustment", not a dark screen.

**Daemon crash-loops after reboot**: The IIO device number may change. The daemon auto-detects it, but if the `aop_als` module loads late, the daemon will retry every 5 seconds (`Restart=always`).

**Brightness doesn't change**: Check `systemctl --user status auto-brightness` and `journalctl --user -u auto-brightness` for errors.

**Manual slider ignored**: The daemon detects slider changes and enters manual override mode. It resumes auto-brightness when ambient light changes by ≥75%.

## License

MIT
