import io
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import fakehid  # noqa: E402
from fakehid import a_reply, b_reply  # noqa: E402

fakehid.install()
import aio_lcd  # noqa: E402

FW13 = b"N9,01,HS,SQ,HydroShift,V3.0C.013,1.3\0"
FW07 = b"N9,01,HS,SQ,HydroShift,V3.0B.02C,0.7\0"


def device(firmware=FW13, status=(0,), reset_answers=True, **kw):
    """A fake HydroShift: answers firmware, handshake, LCD control, 0x17 and (optionally) reset."""
    def responder(pkt):
        rid, cmd = pkt[0], pkt[1]
        if rid == 0x01 and cmd == aio_lcd.GET_FIRMWARE:
            return [a_reply(cmd, firmware), a_reply(cmd, b"Oct 23 2025\0")]
        if rid == 0x01 and cmd == aio_lcd.HANDSHAKE:
            return [a_reply(cmd, bytes([0, 0, 0x0B, 0xB8, 1, 30, 5]))]
        if rid == 0x01 and cmd == aio_lcd.RESET_DEVICE:
            return [a_reply(cmd, b"\x02"), a_reply(cmd, b"\x01")] if reset_answers else []
        if rid == 0x02 and cmd == aio_lcd.LCD_CONTROL:
            return [b_reply(cmd, pkt[11:19])]
        if rid == 0x02 and cmd == aio_lcd.LCD_AVAILABLE:
            return [b_reply(cmd, bytes(status))] if status is not None else []
        return []
    dev = fakehid.FakeDevice(responder=responder, **kw)
    fakehid.state.device = dev
    return dev


class Version(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(aio_lcd.parse_fw_version("N9,01,HS,SQ,HydroShift,V3.0C.013,1.3"), (1, 3))
        self.assertEqual(aio_lcd.parse_fw_version("N9,01,HS,SQ,HydroShift,V3.0B.02C,0.7"), (0, 7))
        self.assertIsNone(aio_lcd.parse_fw_version("garbage"))
        self.assertIsNone(aio_lcd.parse_fw_version(""))

    def test_supports_reset_follows_firmware(self):
        device(firmware=FW07)
        lcd = aio_lcd.AioLCD()
        self.assertTrue(lcd.supports_reset)          # unknown yet: do not rule it out
        lcd.firmware()
        self.assertFalse(lcd.supports_reset)
        device(firmware=FW13)
        lcd = aio_lcd.AioLCD()
        lcd.firmware()
        self.assertTrue(lcd.supports_reset)


class Status(unittest.TestCase):
    def test_available(self):
        device(status=(0,))
        self.assertEqual(aio_lcd.AioLCD().lcd_status(), "available")

    def test_busy(self):
        device(status=(1,))
        lcd = aio_lcd.AioLCD()
        self.assertEqual(lcd.lcd_status(), "busy")
        self.assertFalse(lcd.is_available())

    def test_wrong_length_is_not_available(self):
        device(status=(0, 0))                        # available means data_len == 1 AND payload 0
        self.assertEqual(aio_lcd.AioLCD().lcd_status(), "busy")

    def test_silence_is_reported_as_no_answer(self):
        device(status=None)
        lcd = aio_lcd.AioLCD()
        self.assertEqual(lcd.lcd_status(timeout_ms=50), "no-answer")
        self.assertTrue(lcd.is_available())          # old behaviour kept for callers of is_available()

    def test_a_flood_of_other_reports_cannot_hang_it(self):
        device(status=None, ambient=lambda: a_reply(aio_lcd.HANDSHAKE, bytes(7)))
        t = time.monotonic()
        self.assertEqual(aio_lcd.AioLCD().lcd_status(timeout_ms=200), "no-answer")
        self.assertLess(time.monotonic() - t, 2.0)


class StubLCD:
    def __init__(self, statuses, supports_reset=True):
        self.statuses = list(statuses)
        self.supports_reset = supports_reset
        self.calls = []

    def lcd_status(self):
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def reset(self):
        self.calls.append("reset")
        return True

    def apply_settings(self):
        self.calls.append("mode1")


class RecoveryLogic(unittest.TestCase):
    def rec(self, lcd, **kw):
        return aio_lcd.Recovery(lcd, pause=0, **kw)

    def test_healthy_screen_is_left_alone(self):
        lcd = StubLCD(["available"])
        r = self.rec(lcd)
        self.assertEqual([r.check() for _ in range(5)], ["ok"] * 5)
        self.assertEqual(lcd.calls, [])

    def test_three_busy_in_a_row_resets_then_reapplies_mode(self):
        lcd = StubLCD(["busy", "busy", "busy", "available"])
        r = self.rec(lcd)
        self.assertEqual([r.check() for _ in range(4)], ["busy", "busy", "recovered", "ok"])
        self.assertEqual(lcd.calls, ["reset", "mode1"])

    def test_a_single_busy_blip_does_nothing(self):
        lcd = StubLCD(["busy", "available", "busy", "busy", "available"])
        r = self.rec(lcd)
        for _ in range(5):
            r.check()
        self.assertEqual(lcd.calls, [])

    def test_old_firmware_gets_no_reset(self):
        lcd = StubLCD(["busy"], supports_reset=False)
        r = self.rec(lcd)
        for _ in range(3):
            r.check()
        self.assertEqual(lcd.calls, ["mode1"])

    def test_no_answer_is_not_treated_as_busy(self):
        lcd = StubLCD(["no-answer"])
        r = self.rec(lcd)
        self.assertEqual([r.check() for _ in range(10)], ["ok"] * 10)
        self.assertEqual(lcd.calls, [])

    def test_gives_up_loudly_when_recovery_does_not_help(self):
        lcd = StubLCD(["busy"])
        r = self.rec(lcd, max_recoveries=2)
        with self.assertRaises(RuntimeError):
            for _ in range(100):
                r.check()
        self.assertEqual(lcd.calls.count("reset"), 2)


class CleanStart(unittest.TestCase):
    def setUp(self):
        self.waited = []
        for name, value in (("INIT_SETTLE_S", 0), ("INIT_PAUSE_S", 0),
                            ("wait_after_reset", lambda *a, **k: self.waited.append(1))):
            old = getattr(aio_lcd, name)
            setattr(aio_lcd, name, value)
            self.addCleanup(setattr, aio_lcd, name, old)

    def resets_sent(self, dev):
        return [w for w in dev.writes if w[0] == 0x01 and w[1] == aio_lcd.RESET_DEVICE]

    def test_firmware_07_skips_the_reset_it_cannot_answer(self):
        dev = device(firmware=FW07, reset_answers=False)
        lcd = aio_lcd.clean_start(reset=True, settle=0)
        lcd.close()
        self.assertEqual(self.resets_sent(dev), [])
        self.assertEqual(self.waited, [])

    def test_firmware_13_still_resets(self):
        dev = device(firmware=FW13)
        lcd = aio_lcd.clean_start(reset=True, settle=0)
        lcd.close()
        self.assertEqual(len(self.resets_sent(dev)), 1)
        self.assertEqual(self.waited, [1])

    def test_unanswered_reset_on_new_firmware_is_still_an_error(self):
        device(firmware=FW13, reset_answers=False)
        with self.assertRaises(RuntimeError):
            aio_lcd.clean_start(reset=True, settle=0)


class Encoder(unittest.TestCase):
    def test_default_keeps_x264_gop(self):
        os.environ.pop("AIO_KEYINT", None)
        self.assertNotIn("keyint=1", " ".join(aio_lcd.encoder_cmd(24)))

    def test_all_idr_flag(self):
        os.environ.pop("AIO_KEYINT", None)
        self.assertIn("keyint=1", " ".join(aio_lcd.encoder_cmd(24, all_idr=True)))

    def test_env_var_still_works(self):
        os.environ["AIO_KEYINT"] = "1"
        self.addCleanup(os.environ.pop, "AIO_KEYINT", None)
        self.assertIn("keyint=1", " ".join(aio_lcd.encoder_cmd(24)))


class StreamHealth(unittest.TestCase):
    def test_recovery_ends_the_run_so_the_encoder_restarts_on_a_keyframe(self):
        passthrough = [sys.executable, "-c",
                       "import sys,shutil;shutil.copyfileobj(sys.stdin.buffer,sys.stdout.buffer)"]
        old = aio_lcd.encoder_cmd
        aio_lcd.encoder_cmd = lambda fps, all_idr=False: passthrough
        self.addCleanup(setattr, aio_lcd, "encoder_cmd", old)
        checks = []

        def health():
            checks.append(1)
            return "recovered" if len(checks) == 2 else "ok"

        s = aio_lcd.Stream(lambda au: None, 24, data_interval=0.01, health=health, health_interval=0.02)
        t = time.monotonic()
        s.run(lambda: b"\x00\x00\x00\x01\x09\x10" + b"\x00\x00\x00\x01\x65" + bytes(32))
        self.assertTrue(s.restart)
        self.assertIsNone(s.fail)
        self.assertLess(time.monotonic() - t, 10)


class Console(unittest.TestCase):
    def test_log_survives_a_cp1252_stream(self):
        old = sys.stdout
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        try:
            aio_lcd.utf8_console()
            aio_lcd.log("экран недоступен — шлю mode=1 заново")
        finally:
            sys.stdout = old


if __name__ == "__main__":
    unittest.main()
