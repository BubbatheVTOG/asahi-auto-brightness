# Asahi Auto-Brightness

Automatic display brightness based on the ambient light sensor (ALS) for Apple Silicon laptops running [Asahi Linux](https://asahilinux.org/).

> **Fork note:** this fork makes three changes against upstream:
> 1. **Backend:** KDE's ScreenBrightness D-Bus API → plain sysfs (direct writes, with `brightnessctl` fallback), so it works on non-KDE desktops (e.g. Hyprland) with no KDE dependencies.
> 2. **Control loop:** EWMA-smoothed lux feeds a two-mode ramp. Large errors get a faster bulk step. Small errors ease toward the target. **0 lux is a valid dark reading** and manual brightness changes set a relative preference instead of pausing auto-brightness.
> 3. **Refactor & tests:** tuning constants live in an immutable `Config` dataclass and all control math is pure, with deterministic tests in `tests/`.
>
> Upstream targets KDE Plasma 6+ on the fixed-step ramp.

Works with the **VD6286** ALS sensor found in M2 MacBook Air (13" and 15") and other Apple Silicon laptops, driven by the `aop_als` kernel module in the [Asahi kernel](https://github.com/AsahiLinux/linux) (regular Fedora Asahi Remix kernels 6.19 and newer; no custom kernel branch is required).

## How It Works

```
VD6286 sensor → aop_als kernel module → IIO sysfs
    → auto-brightness daemon (reads lux from IIO sysfs)
    → /sys/class/backlight/<device>/brightness (brightnessctl fallback)
```

The daemon reads lux directly from the IIO sensor sysfs node, smooths it with an EWMA, and maps it to a brightness target through a piecewise-linear curve. Every 100 ms by default, it takes a bulk step of up to 2000 units if the error is greater than 1500, or a smaller proportional step otherwise. Neither step crosses the current target. A fixed floor-to-maximum target takes five ticks (~0.5 s) with the defaults; a real light change also passes through the lux filter, so the visible response can take longer. Writes go straight to the backlight sysfs node when permitted, otherwise via `brightnessctl -d <device>`.

Key features (inspired by [macbook-ambient-sensor](https://github.com/juicecultus/macbook-ambient-sensor)):
- **Two-mode ramp** — fast bulk moves and proportional easing near the target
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

The daemon checks the **raw** backlight against its last accepted setting, during ramps and while idle:

- A change of at least 4 raw steps must persist for 3 consecutive ticks with valid readings. Smaller nudges do not set a preference. On `apple-panel-bl` with a maximum of 509, 4 raw steps are about 0.8% of the range.
- After a successful write that changes the raw value, the daemon waits 30 ticks (~3 s at the default poll rate) before counting mismatches. Redundant writes do not restart this grace period, and there is no grace period before the first write.
- A mismatch of 4 or more steps holds ramp writes while the daemon waits or confirms the change. This avoids overwriting a possible manual adjustment. The ramp continues normally when there is no qualifying mismatch.

When the daemon accepts manual input, it logs `manual brightness change detected` with the old and new raw values and the new offset.

### Manual detection tuning

| `Config` field | Default | Description |
|----------------|---------|-------------|
| `manual_raw_delta` | 4 | Raw steps the live backlight must differ from the daemon's last successful write to count as a divergence. ≥4 avoids quantization noise and a couple of steps of readback jitter. |
| `manual_divergence_ticks` | 3 | Consecutive diverging ticks required before a divergence is accepted as manual. Raises the bar against transient drift; a held manual change still qualifies promptly. |
| `manual_settle_grace` | 30 | Ticks after a successful changed-raw write during which divergence is presumed hardware settling, not user input (~3 s at the default 10 Hz poll). Only re-armed by a write that changes the raw. |

Earlier versions paused auto-brightness after a manual change until ambient light shifted by at least 75%, with a 5-lux minimum. That pause/resume rule no longer applies: ambient changes track the curve plus the preference offset without a 75% reset.

## Zero lux

A 0 lux reading is treated as a valid dark reading, not a sensor error. The `LUX_CURVE` maps 0 lux to 2% brightness (the floor), so in the dark the screen dims to the floor — relative to any preference offset you've set (e.g. +500 over the curve lands at `clamp(200 + 500, floor, NORM_MAX)` = 700 in the dark). A sensor that is stuck at zero (for example, a missing calibration file) therefore holds the screen at the floor (or floor + preference) in the dark — it does not drive the screen black, and it does not pause auto-brightness. See [Troubleshooting](#troubleshooting) for the stuck-at-zero case.

## Prerequisites

- **Kernel**: Asahi kernel **6.19 or newer** with `CONFIG_IIO_AOP_SENSOR_ALS=m` (the `aop_als` driver first landed in the Asahi 6.19 kernel series). Earlier kernels lack the driver entirely. Built as a module, it exposes the sensor as a standard IIO device.
- **Firmware**: the `aop-als-cal.bin` ALS calibration blob, served to the kernel under `/lib/firmware/`. There are two valid locations depending on how you obtained it (see [Extracting Calibration Data](#extracting-calibration-data)):
  - `/lib/firmware/vendor/apple/aop-als-cal.bin` — written by the official Asahi installer's vendor firmware package (loaded from the ESP at boot via dracut; `/lib/firmware/vendor` symlinks to `/vendorfw`).
  - `/lib/firmware/apple/aop-als-cal.bin` — written manually from an `ioreg` dump via `extract-als-cal.py`.
  The driver requests firmware by the name `apple/aop-als-cal.bin`; the kernel firmware loader searches `/lib/firmware/` (including the `vendor` symlink), so either location satisfies the request.
- **Packages**: Python 3 and `brightnessctl` (fedora's `iio-sensor-proxy` is useful for desktop integration and DE auto-brightness, but this daemon reads lux straight from the IIO sysfs node `/sys/bus/iio/devices/iio:device*/in_illuminance_input` and does not depend on the D-Bus service).
- **Desktop**: any DE/WM with a backlight device (tested on Hyprland); `brightnessctl` installed

## Installation

### 1. Extract ALS calibration

The ALS sensor needs its per-unit factory calibration blob from macOS. See [Extracting Calibration Data](#extracting-calibration-data) for the two supported paths — the **official Asahi installer** (recommended) or the **manual `ioreg` + `extract-als-cal.py`** method. The file must end up at `/lib/firmware/vendor/apple/aop-als-cal.bin` (installer) or `/lib/firmware/apple/aop-als-cal.bin` (manual).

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

The ALS sensor requires factory calibration data from macOS. Without this calibration file, the ALS sensor will report **0 lux**. The calibration data is device-specific (per-unit factory calibration), so it must come from your own machine — there is no shared blob to download.

The kernel driver (`aop_als`, regular Asahi kernel 6.19+) requests the firmware by name `apple/aop-als-cal.bin`, and the Linux firmware loader resolves that under `/lib/firmware/`. Two supported paths produce that file.

### Path A — Official Asahi installer (recommended)

This is the path used when you install or re-run the [Asahi installer](https://alx.sh). You do **not** need to boot macOS manually, capture an `ioreg` dump, or copy files by hand — the installer collects the calibration from your machine and packages it for you.

1. From a running Asahi system, shut down normally.
2. Press and hold the **power button** until "Loading startup options…" appears, then release it.
3. Click **Options** (Recovery). Authenticate with your macOS user credentials when prompted.
4. In Recovery, open Terminal (**⌘⇧T**, or *Utilities → Terminal*).
5. Run the installer:
   ```bash
   curl https://alx.sh | sh
   ```
6. Choose **Rebuild vendor firmware package** (this is the option that re-extracts vendor firmware — including the ALS calibration — from macOS).
7. Quit the installer and **reboot**.

What this writes: the installer gathers `apple/aop-als-cal.bin` (from the macOS `ioreg` `als` node / FactoryData) and packs it into the **vendor firmware package** on the ESP. At boot, the Asahi dracut module (`99asahi-firmware`) unpacks that package into the initramfs at `/vendorfw/` and the `linux-firmware` loader also sees it as `/lib/firmware/vendor/apple/aop-als-cal.bin`. The vendor package is refreshed from the ESP on each boot. Booting the full macOS desktop is not required; Recovery's terminal is sufficient.

### Path B — Manual `ioreg` + `extract-als-cal.py` (alternative)

Use this if you prefer to extract the calibration yourself, or if the official installer is unavailable. It writes the file to a **different** persistent location: `/lib/firmware/apple/aop-als-cal.bin`. `extract-als-cal.py` is **part of this repository** (it ships in the upstream `juicecultus/asahi-auto-brightness` distribution, not a third-party tool); it parses a macOS `ioreg -l -a` XML plist dump and pulls the `CalibrationData` blob from the `AppleSPUVD6286` (or similar ALS) node.

1. Boot into macOS and capture the ioreg dump:
   ```bash
   ioreg -l -a > ioreg-full.xml
   ```
2. Copy `ioreg-full.xml` to your Linux system, then extract and install the calibration:
   ```bash
   python3 extract-als-cal.py ioreg-full.xml
   sudo cp aop-als-cal.bin /lib/firmware/apple/aop-als-cal.bin
   sudo dracut --force --kver $(uname -r)
   ```
3. Reboot.

The manual copy to `/lib/firmware/apple/` is a plain on-disk file, independent of the ESP-backed vendor package, and survives reboots on its own. If both copies exist they are equivalent data; keep whichever you prefer, but do not assume one silently replaces the other — the kernel loads whichever file the firmware loader finds first, so remove the copy you do not intend to use if you want deterministic provenance.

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

All tuning lives in the frozen `Config` dataclass. The environment variables below override the corresponding defaults.

| `Config` field | Default | Override | Description |
|----------------|---------|----------|-------------|
| `poll` | 0.1s | `AB_POLL` | How often to read the sensor |
| `gain` | 0.35 | `AB_GAIN` | Near-mode proportional gain per tick (fraction of error) |
| `ema` | 0.35 | `AB_EMA` | EWMA weight for new lux samples |
| `max_step` | 800 | — | Near-mode step cap (8% of range) |
| `bulk_threshold` | 1500 | `AB_BULK_THRESHOLD` | Use bulk mode above this error (15% of range) |
| `bulk_step` | 2000 | `AB_BULK_STEP` | Bulk-mode step cap (20% of range); `0` disables bulk mode |
| `deadband` | 10 | — | No write when within this of the target |
| `floor` | 200 | — | Floor brightness (units out of 10000) |
| `manual_raw_delta` | 4 | — | Raw steps the live backlight must differ from the daemon's last write to count as a divergence (≥4 avoids quantization noise and readback jitter) |
| `manual_divergence_ticks` | 3 | — | Consecutive diverging ticks required before a divergence is accepted as manual |
| `manual_settle_grace` | 30 | — | Ticks after a successful changed-raw write during which divergence is presumed settling, not user input (~3 s at 10 Hz) |

The preference offset is clamped to ±`NORM_MAX` (the full normalized range) and is not separately configurable; the written brightness is then clamped to `[floor, NORM_MAX]`.

## Tested Hardware

- This fork: MacBook Air 13" M2 (J413) — VD6286 sensor, Fedora Asahi Remix 45, Hyprland
- MacBook Air 15" M2 (J415) — VD6286 sensor, Asahi Fedora 42, KDE 6.6 (upstream)

## Troubleshooting

**Brightness stays at the floor and the room is dark**: the ALS is reading 0 lux. This is a valid dark reading — the curve maps 0 lux to the floor (2%). If the room is genuinely dark, this is correct. If the room is lit, the sensor is stuck at zero, usually a missing or wrong calibration file. Re-extract the calibration via the [official Asahi installer](#path-a-official-asahi-installer-recommended) (rebuild the vendor firmware package) or the [manual `ioreg` path](#path-b-manual-ioreg-extract-als-calpy-alternative), then reboot (see [Extracting Calibration Data](#extracting-calibration-data)). Verify the file is present at `/lib/firmware/vendor/apple/aop-als-cal.bin` (installer) or `/lib/firmware/apple/aop-als-cal.bin` (manual) and that you regenerated the initramfs with `sudo dracut --force --kver $(uname -r)` for the manual path.

**Daemon crash-loops after reboot**: The IIO device number may change. The daemon auto-detects it, but if the `aop_als` module loads late, the daemon will retry every 5 seconds (`Restart=always`).

**Brightness doesn't change**: Check `systemctl --user status auto-brightness` and `journalctl --user -u auto-brightness` for errors.

**Restarting the daemon changed my brightness**: It should not. On startup the daemon anchors its preference offset to your current backlight so the first auto tick targets (approximately) your current brightness; only subsequent ambient changes move it. If you see an immediate jump on restart, check that the sensor is reporting a valid lux value at startup.

## License

MIT
