# Asahi installer bootstrap script

A verbatim copy of the script served at <https://alx.sh>, kept so the calibration
instructions survive if that address moves.

- Source: [AsahiLinux/asahi-installer, `scripts/bootstrap-prod.sh`](https://github.com/AsahiLinux/asahi-installer/blob/ba24e80b74ad/scripts/bootstrap-prod.sh)
- Retrieved: 2026-12-23, identical to what alx.sh served
- SHA-256: `4818f37e1a4f11c3aa2c09e8d66f8f8f308f3be2f903715d93c572ea7c22e754`
- License: MIT, see [LICENSE](LICENSE)

Run it from macOS or Recovery with `sh alx.sh`. It is only a bootstrapper: it
still downloads the installer itself from `cdn.asahilinux.org` (v0.9.2, about
22 MB, when this copy was made) and its device data from GitHub, so it does not
work offline. Prefer the live script when you can reach it.
