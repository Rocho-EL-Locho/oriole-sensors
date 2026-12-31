# Changelog

## 1.1.1 (2026-12-31)

1.1.0 was never published.

- New: `AccelerometerTilt` (`face-up`, `face-down`, `vertical`, `tilted-up`, `tilted-down`, the words of iio-sensor-proxy) for
  programs that claim it with `org.oriole.Tilt`. The accelerometer only runs meanwhile; `ClaimAccelerometer` still only starts the
  sensor for the screen rotation. `oriole-gestures` from `oriole-plasma` 1.4.0 uses
  it to end the ringtone when the phone is turned over. **Not tried on the phone yet**, in particular whether z points out of the screen.

## 1.0.1 (2026-12-18)

- Fixed: the factory calibration of the sensors was missing on fresh installs. The fingerprint service keeps the
  `persist` partition mounted read-write in its own mount namespace, so `oriole-sensors-prepare` could not mount it a
  second time read-only. It now falls back to `debugfs`, which reads the files without mounting and without writing.
  New dependency: `debugfs` (e2fsprogs).
- Checked on the phone: 8 registry scripts are loaded again (2 from Google's board configuration, 6 factory calibration
  files), as before the move.

## 1.0.0 (2026-12-17)

First release as a separate repository. Before, the code lived in the main project as `tools/usf` and inside the
device package.

- Everything translated to English: code, comments, log messages, command names and the README.
- Renamed: service `oriole-sensoren` → `oriole-sensors`, `oriole-sensoren-vorbereiten` → `oriole-sensors-prepare`,
  tool `usf.py` → `oriole-usf` (commands `status`, `reg`, `load`, `check`, `finish`, `sensors`, `sample`), modules
  `flach.py` → `flatbuf.py` and `licht.py` → `ambient_light.py`.
- New paths: `/usr/lib/oriole-sensors/`, registry scripts in `/usr/lib/firmware/oriole-sensors/registry`, factory
  calibration in `/var/lib/oriole-sensors`.
- The sunlight mode looks for the panel attribute `sunlight` first and still accepts the older name `sonne`.
- `make install` and `make check`; `conformance/check.sh` runs the tests against Google's `libusf.so` under qemu.
- Behaviour unchanged otherwise: 40 tests pass, including those against Google's library.
