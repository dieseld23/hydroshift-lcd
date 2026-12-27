# Flashing firmware 0.7 from Linux, step by step

For the HydroShift LCD 360SW, USB `0416:7398` only.

These steps use the upstream flashing tool exactly as it was at commit `6842a3c`, with the
official Lian Li 0.7 image. That is the code the upstream author reports using for several
1.3 → 0.7 → 1.2 → 0.7 cycles on one unit. The steps were written from reading that tool and its
README; the person who wrote this page has not run them on a cooler.

This fork's `tools/aio_fw.py` adds safety checks (image checksum and model, another program
talking to the device, the reply shapes) and has unit tests, but it has not yet been used for a
real flash. Until someone reports that it has, the commands below check out the upstream commit.

## Before you start

- **Flashing can leave the cooler's controller unusable.** The flash is handled by the firmware
  that is running. If the device ends up unable to talk over USB there may be no way to
  re-flash it.
- **Don't unplug, reboot, sleep or power off during the flash.** It takes about a minute.
- **Let the PC sit idle while it runs.** The pump stops for a few seconds when the controller
  restarts.
- **Only flash the file named below, and only after its checksum matches.** The upstream tool at
  this commit does not check which model an image is for. Never use an image for another pid.
- **What you give up on 0.7:** the `0x8E` command and the 512-byte channel. A stuck screen then
  needs a replug.

## 1. Stop anything that talks to the cooler

```bash
systemctl list-units --all | grep -i -E 'lian|openrgb|aio-lcd'
systemctl --user list-units --all | grep -i -E 'lian|openrgb|aio-lcd'
pgrep -a -i -f 'lianli|openrgb|aio_lcd'
```

Stop a service with `sudo systemctl stop <name>` (or `systemctl --user stop <name>`), and close
OpenRGB if it is open. The tool at this commit does not detect other programs, and their traffic
could be mistaken for upload confirmations.

Confirm the cooler is on the bus:

```bash
lsusb | grep -i 0416
```

You should see `0416:7398`. If you see `0416:3f0b` it is in its bootloader; wait and check again.

## 2. Install what the tool needs

Debian/Ubuntu:

```bash
sudo apt install git python3-venv libhidapi-hidraw0
```

Fedora:

```bash
sudo dnf install git python3 hidapi
```

## 3. Get the tool and the image

```bash
git clone https://github.com/prikotov/hydroshift-lcd.git ~/hydroshift-lcd
cd ~/hydroshift-lcd
git checkout 6842a3c
python3 -m venv venv
venv/bin/pip install hid
```

## 4. Verify the image

```bash
sha256sum firmware/bin/fw7398_v0.7_V300B02C.bin
```

It must print exactly:

```
6946a44aae236310ca1bd9bcf97be8aea0f7c86b16a670cc94c00b64dcb2589e
```

**Stop if it doesn't match.** Then run the tool's own offline check:

```bash
venv/bin/python tools/aio_fw.py verify firmware/bin/fw7398_v0.7_V300B02C.bin
```

It should end with `образ годен для прошивки` ("image is fit for flashing") and show the build as
`Oct 22 2024 N9,01,HS,SQ,HydroShift,V3.0B.02C,0.7`.

## 5. Check the tool can talk to the cooler

```bash
sudo venv/bin/python tools/aio_fw.py status
```

Expect a `handshake:` line with the pump speed and a `прошивка:` ("firmware") line showing the
current version. **Don't go on if this fails or shows nothing.**

## 6. Flash

```bash
sudo venv/bin/python tools/aio_fw.py flash firmware/bin/fw7398_v0.7_V300B02C.bin --yes
```

What you should see, in order:

1. `загрузка: 622556 байт, 615 пакетов` — upload starting, 615 packets.
2. Progress lines every 100 packets: `… 100/615 пакетов`.
3. A 2-second pause, then `ответ активации:` — the activation reply.
4. `жду перезагрузку устройства…` — waiting for the controller to restart. The pump pauses here.
5. `устройство ушло с шины`, then `устройство вернулось на шину` — it left USB and came back.
6. A new `handshake:` and `прошивка:` line, now showing `...V3.0B.02C,0.7`.
7. `=== готово: прошивка применена, помпа снова на связи ===` — done.

### If it doesn't go that way

| Message | Meaning | What to do |
|---|---|---|
| `ОБРАЗ НЕ ГОДЕН` | The image failed the tool's check | Nothing was sent. Re-check the file and its checksum. |
| `нет ACK на пакет N/615` | A packet wasn't confirmed during upload | Nothing was activated; the firmware is unchanged. Run `status`, make sure nothing else is using the device, and try again. |
| `ОШИБКА: нет ответа на активацию` | No reply to the activate command | The cooler keeps its current firmware. Run `status` before trying again. |
| `устройство не перезагрузилось — активация не принята` | The controller didn't restart | Still on the old firmware. Run `status`. |
| `устройство 0416:7398 не найдено на шине` right after the wait | The controller left USB and hadn't returned within 40 s | **Don't cut power straight away.** Wait a minute, then run `lsusb \| grep -i 0416` and `status` again. If it shows `0416:3f0b` it is in the bootloader; give it more time. If it still hasn't returned, replug its USB cable and run `status`. |

## 7. Confirm

```bash
sudo venv/bin/python tools/aio_fw.py status
```

The `прошивка:` line should show `N9,01,HS,SQ,HydroShift,V3.0B.02C,0.7`.

If you also run L-Connect on Windows, it will probably offer a firmware update back to 1.3.
Decline it if you want to stay on 0.7.

## Going back to 1.3

Same procedure with the 1.3 image from the same folder:

```bash
sha256sum firmware/bin/fw7398_v1.3_V300C013.bin
```

Expected: `2eb94655992f73c0faa551318e315b42b2b1e6b68fe6fb5ed6895f289f896cc3`

```bash
sudo venv/bin/python tools/aio_fw.py flash firmware/bin/fw7398_v1.3_V300C013.bin --yes
```
