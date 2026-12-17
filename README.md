# oriole-sensors

Sensor service for the Google Pixel 6 (`oriole`, Tensor gs101) on Linux. It starts the phone's sensor hub the way
Android does and offers rotation, ambient light and proximity to the desktop through the usual D-Bus interface of
[iio-sensor-proxy](https://gitlab.freedesktop.org/hadess/iio-sensor-proxy), so KWin (Plasma Mobile) and Phosh work
without changes.

Part of the unofficial [Pixel 6 port of Nura (formerly postmarketOS)](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial). Issues and questions go to the
[main project](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/issues).

> [!IMPORTANT]
> Code and text in this repository were written largely with AI (Claude). Nura and postmarketOS
> [do not accept AI-generated contributions](https://docs.nura.eco/policies-and-processes/development/ai-policy.html):
> do not submit anything from here to them, not even in parts or rewritten, and do not ask them for help with it.
> This is not an official project of Nura, postmarketOS or Google.

## What it does

On the Pixel 6 the sensors are not connected to the main processor. They hang off the AoC (Always-on Compute), a
separate low-power DSP whose firmware runs Google's sensor framework USF. Linux talks to it through two character
devices of the AoC channel driver. This service:

- **loads the sensor settings into the AoC at boot**, like Android's sensor HAL (`SensorHal::LoadRegistry`): Google's
  registry scripts that match this board, then the factory calibration from the `persist` partition, then the mark
  `/ loaded=1`. Without that mark the memory interface stays powered in deep sleep.
- **provides `net.hadess.SensorProxy`** on the system bus:
  - *orientation* from the AoC's own "device orientation" sensor, the same one Android uses for screen rotation;
  - *ambient light* from the AoC sensor "auto brightness", debounced exactly like Android's
    `AutomaticBrightnessController` with the Pixel 6 thresholds;
  - *proximity* with Android's timing: near at once, far after 250 ms (screen off at the ear during calls).
- **switches the panel's sunlight mode** (high brightness) above 10 000 lux like Android's
  `HighBrightnessModeController`.

Sensors only run while a client has claimed them, and none of them wakes Linux from sleep. Access is checked with
polkit like in iio-sensor-proxy (`net.hadess.SensorProxy.claim-sensor`).

## Documentation

Background, protocol details and measurements are in the main project (in German):

| Topic | Document |
|---|---|
| USF protocol, the start-up service, results on the phone | [Sensors over USF](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/e/2026-12-15-sensoren-usf-protokoll.md) |
| Proximity and the screen at the ear | [Section 9 of the same document](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/e/2026-12-15-sensoren-usf-protokoll.md#9-näherung-bildschirm-am-ohr-aus-2026-12-17-gerät-r59) |
| Automatic brightness: Android's values, curve and deviations | [Automatic brightness](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/e/2026-12-16-automatische-helligkeit.md) |
| Groundwork: what Android's HAL does, how the registry works | [USF registry and sensors](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/vorarbeit/2026-11-24-usf-registry-sensoren.md) |
| Building the whole system | [Building](https://github.com/Rocho-EL-Locho/pixel6-nura-postmarketos-unofficial/blob/main/docs/building.md) |

## Requirements

- the kernel of the Pixel 6 port with the AoC drivers (`aoc_channel_dev`, `aoc_char_dev`, `aoc_control_dev`)
  and the AoC firmware running;
- Google's registry scripts in `/usr/lib/firmware/oriole-sensors/registry` (and `append/`). They come from
  `/vendor/etc/sensors/registry` of the official factory image and are **not** part of this repository;
- Python 3 with PyGObject, polkit, and the polkit policy of iio-sensor-proxy (`iio-sensor-proxy` must not run).
- `debugfs` from e2fsprogs, to read the factory calibration when `persist` is already mounted elsewhere.

## Installation

```sh
make install DESTDIR=/ PREFIX=/usr
systemctl enable --now oriole-sensors.service
```

This installs:

| Path | What |
|---|---|
| `/usr/lib/oriole-sensors/oriole-sensors` | the service |
| `/usr/lib/oriole-sensors/oriole-sensors-prepare` | waits for the AoC, loads the channel drivers, copies the factory calibration to `/var/lib/oriole-sensors` |
| `/usr/lib/oriole-sensors/{usf,flatbuf,ambient_light}.py` | USF protocol, FlatBuffers, light controller |
| `/usr/bin/oriole-usf` | command-line tool (see below) |
| `oriole-sensors.service`, `oriole-sensors-prepare.service` | systemd units |

Environment variables for testing: `SENSOR_REGISTRY` (scripts), `SENSOR_CALIBRATION` (factory calibration).

## The `oriole-usf` tool

```sh
sudo oriole-usf status                      # registry loaded? how many sensors?
sudo oriole-usf sensors                     # list all sensors of the AoC
sudo oriole-usf sample "ambient light" --rate 5 --duration 3
sudo oriole-usf reg /dev                    # show part of the registry
     oriole-usf check DIR                   # which scripts would be loaded on this device (no AoC needed)
```

Load registry scripts only as whole scripts (`load`), never line by line: otherwise the AoC creates sensors without
their settings. `load` leaves out `/dev/ftm5` and `/tbn` unless `--with-touch` is given, because the kernel does
not support handing the touch bus over to the AoC yet.

## Turning it off

Do **not** simply disable the service: without the mark `/ loaded=1` the memory interface stays powered in deep sleep.
To run without sensors, move the scripts away and reboot; the service then only sets the mark:

```sh
mv /usr/lib/firmware/oriole-sensors/registry /usr/lib/firmware/oriole-sensors/registry.off
```

## Tests

```sh
make check          # needs Python 3, PyGObject and dbus-daemon; runs the service on a private bus with a fake AoC
```

`conformance/check.sh` additionally runs the tests against Google's own USF server from `libusf.so` under
`qemu-aarch64`, to check that this implementation sends the same bytes and parses scripts the same way. It needs
files from the factory image that you have to extract yourself (see the top of the script).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
