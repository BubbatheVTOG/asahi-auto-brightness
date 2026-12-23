# Asahi Auto-Brightness

Automatic display brightness based on the ambient light sensor (ALS) for Apple Silicon laptops running [Asahi Linux](https://asahilinux.org/).

> **Fork note:** this fork makes three changes against upstream:
> 1. **Backend:** KDE's ScreenBrightness D-Bus API → plain sysfs (direct writes, with `brightnessctl` fallback), so it works on non-KDE desktops (e.g. Hyprland) with no KDE dependencies.
> 2. **Control loop:** a smooth brightness curve learns from manual adjustments. The daemon waits for abrupt light changes to settle, then fades toward the new target. **0 lux is a valid dark reading.**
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

The daemon reads lux from IIO sysfs every 100 ms by default. After an abrupt change, it waits for the light reading to settle before choosing a new brightness target rather than chasing intermediate readings. It then fades toward that target at a pace tuned for perceived brightness, moving one raw backlight step at a time near the minimum. Adjacent integer levels can still look different in the dark; the daemon cannot command values between them. Writes go straight to the backlight sysfs node when permitted, otherwise via `brightnessctl -d <device>`.

Key features (inspired by [macbook-ambient-sensor](https://github.com/juicecultus/macbook-ambient-sensor)):
- **Smooth target curve** — brightness targets change continuously with ambient light and never decrease as lux rises
- **Learns your preferences** — remembers manual brightness settings at different ambient light levels
- **0 lux is a valid dark reading** — the default curve maps it to the floor; you can teach the daemon a different setting for darkness
- **No desktop dependencies** — works on Hyprland and other non-KDE sessions
- **Minimum brightness floor** — prevents black screen
- **Auto-detects sensor** — IIO device number varies across reboots; found automatically

## Manual adjustments and preference tracking

A confirmed brightness-key or slider adjustment teaches the daemon a screen brightness for the ambient light it first observed during the adjustment, not the light after the confirmation delay.

- Manual adjustments at similar light levels update the same learned point. Readings are considered similar within 20% of the learned lux value, with a minimum tolerance of 1 lux. The exception is 0 lux: darkness has its own point, which other readings never overwrite.
- Distinct points shape a continuous target curve using monotonic cubic interpolation on a `log(1 + lux)` scale. Two settings can establish a useful dark-to-bright curve; add another only where the result is consistently off. If learned settings conflict (for example, a brighter screen setting at a lower lux reading), the daemon resolves the conflict in the effective curve so the target never decreases as lux rises. This does not overwrite the original learned records.
- With no learned points, the daemon uses the default curve. On restart it starts from the current backlight level and fades toward the target for the current light.

The daemon checks the **raw** backlight during fades as well as while idle. It requires a large enough, sustained change to distinguish manual input from readback noise. It holds its own writes while a possible manual adjustment is being confirmed. When it accepts the adjustment, it logs `manual brightness change detected` with the old and new raw values and the light level used to learn the preference.

### Reset learned preferences

Preferences are saved to `$XDG_STATE_HOME/asahi-auto-brightness/preferences.json`, or `~/.local/state/asahi-auto-brightness/preferences.json` if `XDG_STATE_HOME` is unset or empty. To return to the default curve, stop the user service first so it cannot write the file again. Use the state directory configured for the service if it differs from your shell's. Copy the file elsewhere first if you want a backup.

```bash
systemctl --user stop auto-brightness.service &&
  rm -f -- "${XDG_STATE_HOME:-$HOME/.local/state}/asahi-auto-brightness/preferences.json"
```

Once the file is removed, start the service again with `systemctl --user start auto-brightness.service` when you are ready. If you launched the daemon manually instead, stop that process before removing its state file.

## Zero lux

0 lux is a valid dark reading. The default curve maps it to the 2% floor, but you can teach the daemon a different setting for darkness.

A dim room can flicker between 0 and 1 lux, so the two are told apart by duration: 0 is treated as 1 until it has lasted 10 seconds (`Config.dark_enter`), and once dark, 1 is treated as 0 until it has lasted 0.5 seconds (`Config.dark_exit`). Readings above 1 end darkness immediately. To teach a setting for darkness, wait at least 10 seconds in the dark before adjusting.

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

The daemon sets brightness directly on the `apple-panel-bl` (or first available) backlight sysfs device, via sysfs writes or `brightnessctl -d <device>`. Manual brightness changes (e.g. brightness keys bound to `brightnessctl`) are detected by comparing the current value against the daemon's last successful write; auto-brightness records the setting for the ambient light at the start of that adjustment.

No KDE components or D-Bus APIs are required.

## Customizing the Brightness Curve

Edit the `LUX_CURVE` table in `auto-brightness`. Each point pairs a lux reading with a brightness percentage (0–100):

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

Keep lux points strictly increasing and brightness percentages nondecreasing. The default curve uses linear interpolation in lux. Learned preferences instead use monotone cubic interpolation on the `log(1 + lux)` axis. The fade controls how quickly the backlight reaches a target; it does not change the curve.

## Development

Run the deterministic regression tests from the repository root (no framework or hardware required; also compatible with pytest):

```bash
python3 tests/test_auto_brightness.py
```

### Fake-sysfs smoke test

Run the checkout in the foreground as your normal user, not through the installed service. Use writable temporary files for **both** sysfs overrides and a separate `XDG_STATE_HOME` so the test cannot overwrite your preferences. The fake device directory must have a unique basename that matches no real backlight or LED: if a sysfs write fails, `brightnessctl` uses that basename to select a device.

```bash
fixture=$(mktemp -d) &&
  device="ab-fake-${fixture##*/}" &&
  test ! -e "/sys/class/backlight/$device" &&
  test ! -e "/sys/class/leds/$device" &&
  mkdir "$fixture/$device" &&
  echo 0 > "$fixture/als" &&
  echo 10 > "$fixture/$device/brightness" &&
  echo 509 > "$fixture/$device/max_brightness" &&
  echo "Fake sensor: $fixture/als; fake backlight: $fixture/$device/brightness" &&
  XDG_STATE_HOME="$fixture/state" ALS_SENSOR="$fixture/als" \
    ALS_BACKLIGHT="$fixture/$device" ./auto-brightness --debug
```

In another terminal, write higher lux values to the printed sensor file, hold the last value, then return to 0. Watch the debug output and the fake brightness file: the daemon should settle before retargeting, fade in both directions without overshooting, and move in single raw steps near the floor. Once the fade finishes and the manual-detection grace period passes, write a noticeably different value to the fake brightness file. Confirm the log records a manual adjustment and that the preference appears only under the fixture's `state/` directory. Stop the test with Ctrl+C, then rerun with the same fixture and overrides to check that the preference is restored. Stop the test before deleting the fixture.

### Real-hardware flashlight check

On an Asahi laptop running the version under test, start in steady, dim light and follow the service log with `journalctl --user -u auto-brightness.service -f`. Shine a flashlight at the ALS, hold it steady, then remove it. Check that the panel fades to a brighter level after the reading settles, then back down, without visibly chasing intermediate readings or jumping in the last few steps near the floor. Repeat in steady light with a manual brightness adjustment and revisit that light level to check that the daemon learned it. A fake-sysfs pass does not verify how the fade looks on a real panel.

## Tuning Parameters

The frozen `Config` dataclass holds the defaults for polling, sensor settling, fading, and manual-change detection. `AB_POLL` overrides the poll interval in seconds (default `0.1`). The daemon clamps targets to `[floor, NORM_MAX]`, normally 2% to 100% of the normalized range.

## Tested Hardware

- This fork: MacBook Air 13" M2 (J413) — VD6286 sensor, Fedora Asahi Remix 45, Hyprland
- MacBook Air 15" M2 (J415) — VD6286 sensor, Asahi Fedora 42, KDE 6.6 (upstream)

## Troubleshooting

**Brightness stays at the floor**: Check the ALS reading. At 0 lux, the default curve targets the floor (2%); this is expected in a dark room. If the sensor stays at 0 lux in a lit room, the calibration file may be missing or incorrect. Re-extract the calibration via the [official Asahi installer](#path-a-official-asahi-installer-recommended) (rebuild the vendor firmware package) or the [manual `ioreg` path](#path-b-manual-ioreg-extract-als-calpy-alternative), then reboot (see [Extracting Calibration Data](#extracting-calibration-data)). Verify the file is present at `/lib/firmware/vendor/apple/aop-als-cal.bin` (installer) or `/lib/firmware/apple/aop-als-cal.bin` (manual) and that you regenerated the initramfs with `sudo dracut --force --kver $(uname -r)` for the manual path.

**Daemon crash-loops after reboot**: The IIO device number may change. The daemon auto-detects it, but if the `aop_als` module loads late, the daemon will retry every 5 seconds (`Restart=always`).

**Brightness doesn't change**: Check `systemctl --user status auto-brightness` and `journalctl --user -u auto-brightness` for errors.

**Restarting the daemon changed my brightness**: It starts from the current backlight level and fades toward the target for the current light, using the default curve if no preferences are saved.

## License

MIT
