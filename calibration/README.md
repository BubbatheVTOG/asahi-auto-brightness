# Sensor calibration backup

`aop-als-cal.bin` is the factory light-sensor calibration of this fork author's
13" M2 MacBook Air (J413). It is the file the `aop_als` kernel driver loads.

**Do not install it on another laptop.** Calibration is specific to each sensor.

To restore it, from the repository root, then reboot (not yet tested as a restore):

```bash
sudo install -Dm644 calibration/aop-als-cal.bin /lib/firmware/apple/aop-als-cal.bin
sudo dracut --force --kver $(uname -r)
```

SHA-256: `9b800943ccca35753f8c1b7dd2308044f82d7db8f06e730311a902c4d0c5a0fa`

The Asahi installer also writes an `HmCA-*` file next to it. That file is left out
on purpose: it contains the Mac's serial number and chip ID, and the kernel driver
does not load it.
