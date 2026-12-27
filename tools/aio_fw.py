#!/usr/bin/env python3
"""aio_fw.py — прошивка LCD Lian Li HydroShift (0416:7398) из Linux.

Точный порт протокола родного L-Connect 3 v2.2.1 (декомпиляция в
research_clients/, сводка в КЛИЕНТ_LCD_реверс.md):

  1. загрузка:  B-канал (report 0x02) cmd 0x0B, чанки по 1013 байт:
     [02][0B][total u32be][num u24be][len u16be][chunk][нулевая набивка до 1024]
     после каждого чанка — чтение входного отчёта (ACK), пауза 10 мс;
     устройство накапливает данные в RAM-буфере 0x80FB8780, в конце
     проверяет магию 78 56 34 12 55 AA AA 55 по смещению 0x80000
     (обр. 0x814DC) и пишет файл c:\\K_DOWNLOAD\\HydroShift.bin с проверкой;
  2. активация: B cmd 0x0A, payload [0x01]; прошивка читает u32@0x6000
     файла, проверяет магию по этому смещению, копирует файл в
     c:\\HydroShift.bin, сверяет копию байт-в-байт и уходит в перезагрузку
     (обр. 0x8101C, код ошибки ответа: 0=ок, 1=нет загрузки, 3=магия,
     0xB=копия не совпала);
  3. ожидание возврата устройства на шину (перезагрузка MCU, окно
     загрузчика 0416:3F0B ~2 c), затем handshake + версия прошивки.

Криптографической подписи в протоколе НЕТ: только магия в заголовке и
сверка копии файла. Официальные .bin с CDN Lian Li подходят как есть
(проверено: u32@0x6000=0x80000, магия@0x80000 у всех четырёх образов).

СЕКЬЮРИТИ:
  - реальная прошивка требует явного флага --yes;
  - перед прошивкой остановить всё, что шлёт на экран (aio-lcd-monitor),
    и не трогать устройство до конца цикла;
  - во время активации помпа останавливается на время перезагрузки MCU
    (~2-5 c, как при уже используемом сбросе 0x8E).

Примеры:
  python3 aio_fw.py verify fw7398.bin          # офлайн-проверка образа
  python3 aio_fw.py status                     # handshake + версия
  python3 aio_fw.py flash fw.bin --yes
"""

import argparse
import hashlib
import os
import re
import sys
import time

try:
    import hid
except ImportError:  # verify работает и без hidapi
    hid = None

VID, PID = 0x0416, 0x7398

A_SIZE, A_HDR = 64, 6
B_SIZE, B_HDR = 1024, 11
B_MAX = B_SIZE - B_HDR                 # 1013 байт полезной нагрузки чанка
IN_SIZE = 512                          # официальный клиент читает 512-байт отчёты

CMD_ACTIVE_FIRMWARE = 0x0A             # B-канал: активировать загруженную прошивку
CMD_UPLOAD_FIRMWARE = 0x0B             # B-канал: данные прошивки чанками
HANDSHAKE, GET_FIRMWARE = 0x81, 0x86   # A-канал

FW_MAGIC = bytes.fromhex("7856341255AAA A55".replace(" ", ""))
FW_MAGIC_OFF = 0x80000                 # где магию ищет прошивка (lit 0x81874)

# --- which model an image is for -------------------------------------------
# The device checks only the header magic, so an image built for a sibling
# model (7399 RGB, 739A TL, Galahad II) passes its check and gets flashed.
# The flasher therefore has to make sure the image matches the model.
KNOWN_PIDS = {
    0x7398: "HydroShift LCD 360SW",
    0x7399: "HydroShift LCD RGB",
    0x739A: "HydroShift LCD TL",
    0x7391: "Galahad II LCD",
    0x7395: "Galahad II Vision",
}
BOOTLOADER_PID = 0x3F0B
# u16le model id inside the image. Present in 1.3 images only: 0.x images end
# before this offset and the 1.2 image holds unrelated data there, so a value
# is trusted only when it is one of KNOWN_PIDS.
PID_OFF = 0x980C5
# Published vendor images (firmware/FIRMWARES.*.md): sha256 -> (pid, version)
KNOWN_IMAGES = {
    "053455e908fc0ee0293fb7d242da86b7c7f706610041414142f7df18a11b8597": (0x7398, "0.6"),
    "6946a44aae236310ca1bd9bcf97be8aea0f7c86b16a670cc94c00b64dcb2589e": (0x7398, "0.7"),
    "0b26462620ebd79124d0ac534ec3f75d20e13f736d91f26c6ab136688e372902": (0x7398, "1.2"),
    "2eb94655992f73c0faa551318e315b42b2b1e6b68fe6fb5ed6895f289f896cc3": (0x7398, "1.3"),
}

DISCARD_PACKETS = 10                   # discardInputPacket(10)
PACKET_PAUSE_MS = 10                   # Thread.Sleep(10) между чанками
READ_TIMEOUT_MS = 10_000               # WriteTimeout = ReadTimeout = 10 c
PRE_ACTIVATE_PAUSE_S = 2.0             # Thread.Sleep(2000) после загрузки
POST_ACTIVATE_PAUSE_S = 5.0            # Thread.Sleep(5000) после активации
REBOOT_WATCH_S = 40.0                  # сколько ждать возврата устройства
POLL_S = 0.3                           # шаг опроса шины при ожидании перезагрузки
OTHER_CLIENT_LISTEN_S = 3.0            # L-Connect: handshake 1/с, 0x17 раз в 2 с


def utf8_console():
    """Messages are Russian; a Windows console (cp1252/cp437) cannot encode
    them and the first print() raised UnicodeEncodeError."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:        # stream not UTF-8 and utf8_console() was not called
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, "replace").decode(enc), flush=True)


# ---------------------------------------------------------------- образ .bin

def verify_image(path):
    """Офлайн-проверка образа прошивки: то, что проверяет само устройство."""
    with open(path, "rb") as f:
        data = f.read()
    errors = []
    if len(data) < FW_MAGIC_OFF + 8:
        errors.append(f"файл короткий: {len(data)} байт (нужно >= {FW_MAGIC_OFF + 8})")
        return errors, data
    if len(data) >= 0x6004:
        ptr = int.from_bytes(data[0x6000:0x6004], "little")
        if ptr != FW_MAGIC_OFF:
            errors.append(f"u32@0x6000 = {ptr:#x}, ожидалось {FW_MAGIC_OFF:#x}")
        else:
            log(f"указатель образа @0x6000 = {ptr:#x} — ок")
    if data[FW_MAGIC_OFF:FW_MAGIC_OFF + 8] != FW_MAGIC:
        errors.append(f"магии {FW_MAGIC.hex()} нет по смещению {FW_MAGIC_OFF:#x}")
    else:
        log(f"магия {FW_MAGIC.hex()} @ {FW_MAGIC_OFF:#x} — ок")
        # заголовок: магия (8) + дата сборки (11) + время (9) + нули + версия
        date = data[FW_MAGIC_OFF + 8:FW_MAGIC_OFF + 8 + 11]
        ver = data[FW_MAGIC_OFF + 8 + 11:].split(b"\0")
        ver = next((v for v in ver[1:] if v.startswith(b"N9")), ver[0])
        log(f"сборка: {date.decode('ascii', 'replace')} {ver.decode('ascii', 'replace')}")
    return errors, data


def embedded_pid(data):
    """Model id stored in the image, or None when the image has none."""
    if len(data) < PID_OFF + 2:
        return None
    pid = int.from_bytes(data[PID_OFF:PID_OFF + 2], "little")
    return pid if pid in KNOWN_PIDS else None


def filename_pid(path):
    """Vendor files are named ..._pid7398.bin."""
    m = re.search(r"pid[_-]?([0-9a-f]{4})", os.path.basename(path), re.I)
    return int(m.group(1), 16) if m else None


def model_name(pid):
    return f"{pid:04X} ({KNOWN_PIDS.get(pid, 'unknown model')})"


def check_target(path, data, target_pid, allow_unknown=False):
    """Is this image meant for target_pid? Returns a list of problems.

    A published image (matched by SHA-256) is authoritative. Anything else is
    refused unless allow_unknown, and even then an image whose embedded id or
    file name says it is for another model is always refused."""
    digest = hashlib.sha256(data).hexdigest()
    known = KNOWN_IMAGES.get(digest)
    if known:
        pid, version = known
        if pid != target_pid:
            return [f"image is firmware {version} for {model_name(pid)}, device is {model_name(target_pid)}"]
        log(f"published image: firmware {version} for {model_name(pid)} — ок")
        return []

    errors = []
    emb, named = embedded_pid(data), filename_pid(path)
    if emb is not None and emb != target_pid:
        errors.append(f"image carries model id {model_name(emb)}, device is {model_name(target_pid)} "
                      "— flashing another model's image can brick the device")
    if named is not None and named != target_pid:
        errors.append(f"file name says pid {model_name(named)}, device is {model_name(target_pid)}")
    if not errors and not allow_unknown:
        errors.append(f"not a published image for {model_name(target_pid)} (sha256 {digest[:16]}…); "
                      "check the file against firmware/FIRMWARES, or pass --allow-unknown-image")
    return errors


# ---------------------------------------------------------------- транспорт

def a_packet(cmd, payload=b""):
    pkt = bytearray(A_SIZE)
    pkt[0], pkt[1] = 0x01, cmd
    pkt[5] = len(payload)
    pkt[A_HDR:A_HDR + len(payload)] = payload
    return bytes(pkt)


def b_packet(cmd, total, num, chunk):
    pkt = bytearray(B_SIZE)
    pkt[0], pkt[1] = 0x02, cmd
    pkt[2:6] = total.to_bytes(4, "big")
    pkt[6:9] = num.to_bytes(3, "big")
    pkt[9:11] = len(chunk).to_bytes(2, "big")
    pkt[B_HDR:B_HDR + len(chunk)] = chunk
    return bytes(pkt)


def parse_b(data):
    """Ответ устройства на B-команду: (cmd, len, payload)."""
    if len(data) < B_HDR or data[0] != 0x02:
        return None, 0, b""
    n = (data[9] << 8) | data[10]
    return data[1], n, bytes(data[B_HDR:B_HDR + n])


class FWSession:
    def __init__(self):
        path = None
        for d in hid.enumerate(VID, PID):
            path = d["path"]
            break
        if path is None:
            raise RuntimeError("устройство 0416:7398 не найдено на шине")
        self.h = hid.Device(path=path)

    def close(self):
        try:
            self.h.close()
        except Exception:
            pass

    def read(self, timeout_ms):
        raw = self.h.read(IN_SIZE, timeout=max(0, int(timeout_ms)))
        return bytes(raw) if raw else b""

    def write(self, pkt):
        n = self.h.write(pkt)
        if n <= 0:
            raise RuntimeError(f"hid write вернул {n}")

    def a_command(self, cmd, timeout_ms=3000):
        self.write(a_packet(cmd))
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            r = self.read(min(100, int((deadline - time.monotonic()) * 1000)))
            if len(r) >= A_HDR and r[0] == 0x01 and r[1] == cmd:
                return r
        return b""

    def discard_input(self, times=DISCARD_PACKETS):
        """Сброс застрявших входных отчётов (discardInputPacket, 50 мс на чтение)."""
        for i in range(times):
            r = self.read(50)
            if not r:
                break
            log(f"— сброшен входной пакет {i + 1}: {r[:11].hex(' ')}")

    def info(self):
        r = self.a_command(HANDSHAKE)
        if r:
            d = r[A_HDR:A_HDR + r[5]]
            pump = int.from_bytes(d[2:4], "big") if len(d) >= 4 else 0
            log(f"handshake: помпа {pump} rpm")
        else:
            log("handshake: нет ответа")
        self.write(a_packet(GET_FIRMWARE))
        ver = []
        for _ in range(2):
            r = self.read(1000)
            if len(r) >= A_HDR and r[1] == GET_FIRMWARE:
                ver.append(r[A_HDR:A_HDR + r[5]].split(b"\0")[0].decode("utf-8", "replace"))
        if ver:
            log(f"прошивка: {' | '.join(ver)}")
        return ver


# ---------------------------------------------------------------- обновление

def read_upload_ack(s):
    """The reply to an upload chunk. Replies to A-channel queries (handshake,
    firmware string) are never upload ACKs: they mean someone else is polling
    the device, and used to be counted as an ACK for a chunk."""
    deadline = time.monotonic() + READ_TIMEOUT_MS / 1000
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return b""
        r = s.read(min(100, max(1, int(left * 1000))))
        if not r:
            continue
        if len(r) >= 2 and r[0] == 0x01 and r[1] in (HANDSHAKE, GET_FIRMWARE):
            continue
        return r


def ensure_no_other_client(s, listen_s=OTHER_CLIENT_LISTEN_S):
    """Refuse to flash while something else talks to the device.

    HID input reports are delivered to every open handle, so replies to
    another program's polling (L-Connect, a monitor service) show up here
    although we asked for nothing."""
    if hid.enumerate(VID, BOOTLOADER_PID):
        raise RuntimeError(f"a device in bootloader mode (0416:{BOOTLOADER_PID:04X}) is on the bus — "
                           "wait for it to finish restarting, then retry")
    deadline = time.monotonic() + listen_s
    while time.monotonic() < deadline:
        r = s.read(100)
        if r:
            raise RuntimeError(
                f"the device sent a report nobody here asked for ({r[:6].hex(' ')}): another program "
                "is talking to it. Close L-Connect / stop the monitor service and retry "
                "(--ignore-other-clients to flash anyway)")


def upload_firmware(s, data):
    """B cmd 0x0B чанками по 1013 байт + чтение ACK после каждого."""
    total = len(data)
    n_chunks = (total + B_MAX - 1) // B_MAX
    log(f"загрузка: {total} байт, {n_chunks} пакетов")
    t0 = time.monotonic()
    odd_ack = False
    for i, off in enumerate(range(0, total, B_MAX)):
        chunk = data[off:off + B_MAX]
        s.write(b_packet(CMD_UPLOAD_FIRMWARE, total, i, chunk))
        r = read_upload_ack(s)
        if not r:
            raise RuntimeError(f"нет ACK на пакет {i + 1}/{n_chunks}")
        if (r[0], r[1]) != (0x02, CMD_UPLOAD_FIRMWARE) and not odd_ack:
            odd_ack = True
            log(f"ВНИМАНИЕ: ACK непривычного вида: {r[:11].hex(' ')}")
        if (i + 1) % 100 == 0 or i + 1 == n_chunks:
            dt = max(time.monotonic() - t0, 1e-6)
            log(f"… {i + 1}/{n_chunks} пакетов, {dt:.1f} с ({(i + 1) / dt:.0f} п/с)")
        time.sleep(PACKET_PAUSE_MS / 1000)


def active_firmware(s):
    """B cmd 0x0A payload [0x01]: устройство проверяет, копирует и уходит в ребут."""
    payload = b"\x01"
    s.write(b_packet(CMD_ACTIVE_FIRMWARE, len(payload), 0, payload))
    deadline = time.monotonic() + READ_TIMEOUT_MS / 1000
    while time.monotonic() < deadline:
        r = s.read(min(100, int((deadline - time.monotonic()) * 1000)))
        if len(r) >= B_HDR and r[0] == 0x02 and r[1] == CMD_ACTIVE_FIRMWARE:
            _, n, d = parse_b(r)
            log(f"ответ активации: payload={d[:4].hex(' ') if d else '(пусто)'} "
                f"(0=ок; 1=нет загрузки, 3=магия, B=копия не совпала — коды в байте после cmd)")
            return True
    return False


def wait_reboot(s, watch_s=REBOOT_WATCH_S):
    """Ждать перезагрузку MCU. Returns:
      "back"   — left the bus and returned;
      "stayed" — never left (activation was not accepted);
      "gone"   — left and did not return within watch_s."""
    log("жду перезагрузку устройства…")
    gone = False
    deadline = time.monotonic() + watch_s
    while time.monotonic() < deadline:
        present = bool(hid.enumerate(VID, PID))
        if not gone and not present:
            gone = True
            log("устройство ушло с шины (перезагрузка)…")
        elif gone and present:
            log("устройство вернулось на шину")
            return "back"
        time.sleep(POLL_S)
    return "gone" if gone else "stayed"


def do_flash(path, allow_unknown=False, ignore_other_clients=False):
    errors, data = verify_image(path)
    if not errors:
        errors = check_target(path, data, PID, allow_unknown)
    if errors:
        for e in errors:
            log(f"ОБРАЗ НЕ ГОДЕН: {e}")
        sys.exit(1)

    log("=== останавливать LCD-службы и не трогать устройство до конца цикла ===")
    s = FWSession()
    try:
        s.info()
        s.discard_input()
        if not ignore_other_clients:
            ensure_no_other_client(s)
        upload_firmware(s, data)
        time.sleep(PRE_ACTIVATE_PAUSE_S)
        if not active_firmware(s):
            log("ОШИБКА: нет ответа на активацию — устройство не перезагрузится, "
                "загрузка осталась в RAM и потеряется при ребуте. Не шить повторно "
                "без раздумий; сначала status.")
            sys.exit(2)
        time.sleep(POST_ACTIVATE_PAUSE_S)
        state = wait_reboot(s)
        if state == "back":
            time.sleep(3.0)
            s.close()
            time.sleep(2.0)
            s = FWSession()
            s.info()
            log("=== готово: прошивка применена, помпа снова на связи ===")
        elif state == "gone":
            boot = bool(hid.enumerate(VID, BOOTLOADER_PID))
            log(f"ОШИБКА: устройство ушло с шины и не вернулось за {REBOOT_WATCH_S:g} с"
                + (f" — оно в загрузчике (0416:{BOOTLOADER_PID:04X})" if boot else "")
                + ". Питание не отключать сразу: подождать минуту, затем status; "
                  "если не вернулось — переподключить USB и снова status.")
            sys.exit(3)
        else:
            log("устройство не перезагрузилось — активация не принята "
                "(код ответа активации выше: 1=нет загрузки, 3=магия, B=копия не совпала)")
            sys.exit(3)
    except RuntimeError as e:
        log(f"ОШИБКА: {e}")
        sys.exit(6)
    finally:
        s.close()


def main():
    utf8_console()
    ap = argparse.ArgumentParser(description="Прошивка HydroShift LCD (0416:7398)")
    ap.add_argument("action", choices=["verify", "status", "flash"])
    ap.add_argument("image", nargs="?")
    ap.add_argument("--yes", action="store_true", help="подтверждение записи прошивки")
    ap.add_argument("--allow-unknown-image", action="store_true",
                    help="accept an image that is not one of the published ones "
                         "(an image for another model is refused regardless)")
    ap.add_argument("--ignore-other-clients", action="store_true",
                    help="flash even if another program is talking to the device")
    args = ap.parse_args()

    if args.action == "verify":
        if not args.image:
            ap.error("нужен путь к .bin")
        errors, data = verify_image(args.image)
        if not errors:
            errors = check_target(args.image, data, PID, args.allow_unknown_image)
        if errors:
            for e in errors:
                log(f"ОБРАЗ НЕ ГОДЕН: {e}")
            sys.exit(1)
        log(f"образ годен для прошивки {model_name(PID)} (проверки устройства воспроизведены)")
    elif args.action == "status":
        if hid is None:
            log("hid module missing — pip install hid (hidapi)")
            sys.exit(5)
        s = FWSession()
        try:
            s.info()
        finally:
            s.close()
    elif args.action == "flash":
        if not args.image:
            ap.error("нужен путь к .bin")
        if not args.yes:
            log("ЗАПИСЬ В УСТРОЙСТВО. Это перепрошьёт MCU экрана/помпы; откат — "
                "официальный .bin той же командой. Для подтверждения добавь --yes.")
            sys.exit(4)
        if hid is None:
            log("hid module missing — pip install hid (hidapi)")
            sys.exit(5)
        do_flash(args.image, args.allow_unknown_image, args.ignore_other_clients)


if __name__ == "__main__":
    main()
