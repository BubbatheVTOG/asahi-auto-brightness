<div align="center">

# 🌗 Asahi Auto-Brightness

**Your MacBook's screen follows the room, and learns how you like it.**

![Asahi Linux](https://img.shields.io/badge/Asahi%20Linux-Apple%20Silicon-black?logo=apple)
![Python](https://img.shields.io/badge/python-3%20stdlib%20only-blue?logo=python&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-green)

</div>

macOS dims your screen at night and brightens it in the sun without being asked.
This small daemon brings that to [Asahi Linux](https://asahilinux.org/). It reads
the ambient light sensor and fades the backlight to match. When you disagree,
press your brightness keys as usual: it remembers what you wanted for that light.

![How it works: every 100 ms the daemon reads the light sensor, decides whether the light has really changed (big changes in under a second, small ones only after holding still for 10 s), takes a brightness from the default curve bent through your lessons, and fades the backlight there. Pressing a brightness key saves a lesson, and an idle tool can ask it to dim.](docs/how-it-works.png)

## ✨ What it does

- **Follows the room**, with gentle fades and single hardware steps in the dark.
- **Stays put.** Flicker within 2 lux or 10% doesn't move the screen.
- **Learns.** A correction reshapes the curve mainly around that light level.
- **Dims on request**, so your idle tool can dim the screen and restore it.
- **Explains itself**: `status`, `simulate`, debug logs, and a skill for AI agents.

Built and tested on Hyprland. It needs no KDE, D-Bus service or Python packages.
Turn off any other auto-brightness or idle dimming, or the daemon will learn
those changes as yours.

## 📈 Light in, brightness out

Every 100 ms the daemon samples the light sensor (`in_illuminance_input`, in whole
lux). With no lessons, these points set the screen, with straight lines between
them:

| Lux | 0 | 1 | 5 | 20 | 50 | 100 | 200 | 400 | 700 | 1000+ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Screen | 2% | 3% | 6% | 12% | 24% | 40% | 60% | 80% | 92% | 100% |

**The curve only goes up: more light never asks for a dimmer screen.** The target
brightness is monotonic: it only rises or stays level as lux rises, with or without lessons. If lessons
contradict each other, the newest wins and older ones are bent to fit. That can
leave flat stretches, and an extreme lesson caps (or lifts) everything on one side
of it.

![Two rows of laptop screens growing brighter from 0 to 1000+ lux. Built-in curve: 2, 3, 6, 12, 24, 40, 60, 80, 92, 100%. After you set 45% at 50 lux: 2, 3, 6, 19, 45, 55, 68, 80, 92, 100%.](docs/brightness-curve.png)

In the second row, one correction raises the brightness at nearby light levels,
leaves dark rooms and daylight alone, and the screens still only get brighter.

This is a promise about the target for a given light level. At any one moment the
screen can differ from the target for the sensor's reading:

- changes within 2 lux or 10% are ignored until they hold still for 10 seconds;
- after you adjust, your setting holds until a larger change;
- idle dimming goes below it.

The curve is `LUX_CURVE` and the timing constants are in `Config`, both at the top
of [`auto-brightness`](auto-brightness).

## 🚀 Install

You need an Asahi kernel **6.19+**, the [sensor calibration](#-sensor-calibration),
Python 3.10+ and `brightnessctl`. Tested on a 13" M2 MacBook Air (J413) with Fedora
Asahi Remix.

```bash
git clone https://github.com/BubbatheVTOG/asahi-auto-brightness
cd asahi-auto-brightness

install -Dm755 auto-brightness ~/.local/bin/auto-brightness
install -Dm644 auto-brightness.service ~/.config/systemd/user/auto-brightness.service

# Lets the `video` group set brightness directly
sudo install -Dm644 99-backlight.rules /etc/udev/rules.d/99-backlight.rules
sudo udevadm control --reload
sudo udevadm trigger --subsystem-match=backlight --action=add

systemctl --user daemon-reload
systemctl --user enable --now auto-brightness
auto-brightness status
```

Not in the `video` group? Run `sudo usermod -aG video $USER` and log in again.

### Idle dimming (optional)

The daemon owns the backlight, so let your idle tool ask it to dim. For `hypridle`:

```ini
listener {
    timeout    = 150
    on-timeout = auto-brightness dim     # fade to 10%, never brighter
    on-resume  = auto-brightness undim
}
```

## 🎛️ Living with it

Just use your brightness keys. Good to know:

- A lesson mostly bends the curve from about ⅛× to 8× the light you taught it in.
- After you adjust, your setting holds until the light changes noticeably.
- True darkness (0 lux) has its own lesson. Wait a couple of seconds after the
  lights go out before adjusting.

Start over (keeps a backup):

```bash
systemctl --user stop auto-brightness
mv ~/.local/state/asahi-auto-brightness/preferences.json{,.bak}
systemctl --user start auto-brightness
```

## 🔍 When something looks off

```console
$ auto-brightness status
daemon    running, pid 124174, sysfs writes
doing     holding your setting until the light changes noticeably
light     sensor 20 lux, screen set for 20 lux
screen    23.6% now, 23.6% target (raw 120/509)
lessons   20 lux = 23.6%
lux           0    1    2    3    5   10   20   50  100  200  400 1000
default %     2    3    4    4    6    8   12   24   40   60   80  100
yours %       2    3    4    6    9   14   24   32   44   60   80  100
recent
  14:42:39  light 100 -> 20 lux (changed), target 12.0%
  14:42:39  manual brightness change detected (raw ours=61 user=120), learned 23.6% at 20 lux
```

In that output, `doing` says why the screen is where it is, and `yours %` is the
curve including your lessons.

```bash
auto-brightness debug on                     # detailed logging, no restart
journalctl --user -u auto-brightness -f      # watch it think
auto-brightness simulate "100:5,0/1@3:30,set=20,0:15"   # replay, no hardware
```

Using an AI agent? Point it at
[`.agents/skills/auto-brightness/SKILL.md`](.agents/skills/auto-brightness/SKILL.md).

| Problem | Likely fix |
| --- | --- |
| Sensor always reads 0 in a lit room | Missing or wrong [calibration](#-sensor-calibration) |
| "backlight writes are failing" | Install the udev rule above |
| Screen oddly bright or dim | Check `status` for a stray lesson, then start over |
| Nothing happens | `systemctl --user status auto-brightness` |

## 📐 Sensor calibration

The light sensor needs your unit's factory calibration from macOS. Without it,
it reads 0 lux. Use either method, then reboot.

**Asahi installer (recommended):** boot into Recovery (hold power, choose
*Options*), open Terminal, run `curl https://alx.sh | sh`, and choose **Rebuild
vendor firmware package**.

The repo keeps [a copy](third_party/asahi-installer/) of the script served at
[alx.sh](https://alx.sh). It only fetches the installer, so it still needs the
Asahi servers.

**By hand:** in macOS run `ioreg -l -a > ioreg-full.xml`, copy the file to Linux,
then:

```bash
python3 extract-als-cal.py ioreg-full.xml
sudo install -Dm644 aop-als-cal.bin /lib/firmware/apple/aop-als-cal.bin
sudo dracut --force --kver $(uname -r)
```

The author's own file is [backed up in `calibration/`](calibration/). Each sensor
is calibrated individually, so don't install it on another laptop.

## 🛠️ Development

```bash
python3 tests/test_auto_brightness.py   # no hardware needed
```

To run the real process against a fake sensor and backlight:

```bash
f=$(mktemp -d); d=ab-fake-${f##*/}; mkdir $f/$d $f/run
echo 100 > $f/als; echo 204 > $f/$d/brightness; echo 509 > $f/$d/max_brightness
XDG_STATE_HOME=$f XDG_RUNTIME_DIR=$f/run ALS_SENSOR=$f/als ALS_BACKLIGHT=$f/$d \
  ./auto-brightness --debug
```

The two `XDG_` variables keep this copy away from your real lessons and running
daemon. Give the fake device a name that no real device has, because
`brightnessctl` picks devices by name.

## 🙏 Credits

A fork of [juicecultus/asahi-auto-brightness](https://github.com/juicecultus/asahi-auto-brightness),
rebuilt around plain sysfs, a learning curve and testable control logic. MIT licensed.
