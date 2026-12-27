import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import fakehid  # noqa: E402

fakehid.install()
import aio_fw  # noqa: E402

BIN = os.path.join(ROOT, "firmware", "bin")
FW13 = os.path.join(BIN, "fw7398_v1.3_V300C013.bin")
FW07 = os.path.join(BIN, "fw7398_v0.7_V300B02C.bin")


def read(path):
    with open(path, "rb") as f:
        return f.read()


class ModelCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, name, data):
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def tl_image(self):
        """A 1.3 image carrying the HydroShift TL id (0x739A), like the vendor's pid739A file."""
        data = bytearray(read(FW13))
        data[aio_fw.PID_OFF:aio_fw.PID_OFF + 2] = (0x739A).to_bytes(2, "little")
        return bytes(data)

    def test_published_images_pass(self):
        for name in sorted(os.listdir(BIN)):
            path = os.path.join(BIN, name)
            errors, data = aio_fw.verify_image(path)
            self.assertEqual(errors, [], name)
            self.assertEqual(aio_fw.check_target(path, data, 0x7398), [], name)

    def test_other_model_image_is_rejected(self):
        # still passes the device's own magic check - that is the whole problem
        path = self.write("HH003CHS_N926HSSQ_HydroShift_V300C013_pid739A.bin", self.tl_image())
        errors, data = aio_fw.verify_image(path)
        self.assertEqual(errors, [])
        self.assertTrue(aio_fw.check_target(path, data, 0x7398))

    def test_embedded_id_mismatch_cannot_be_overridden(self):
        path = self.write("renamed.bin", self.tl_image())
        errs = aio_fw.check_target(path, read(path), 0x7398, allow_unknown=True)
        self.assertTrue(any("739A" in e.upper() for e in errs), errs)

    def test_filename_mismatch_cannot_be_overridden(self):
        # 0.x images carry no id at PID_OFF, so the filename is the only other clue
        data = bytearray(read(FW07))
        data[0x100] ^= 0xFF                       # any change -> not a published image
        path = self.write("HH003CHS_N926HSSQ_HydroShift_V300B02E_pid739A.bin", bytes(data))
        errs = aio_fw.check_target(path, bytes(data), 0x7398, allow_unknown=True)
        self.assertTrue(errs)

    def test_unknown_image_needs_explicit_override(self):
        data = bytearray(read(FW13))
        data[0x100] ^= 0xFF
        path = self.write("custom.bin", bytes(data))
        self.assertTrue(aio_fw.check_target(path, bytes(data), 0x7398))
        self.assertEqual(aio_fw.check_target(path, bytes(data), 0x7398, allow_unknown=True), [])

    def test_published_hash_wins_over_a_wrong_filename(self):
        path = self.write("whatever_pid739A.bin", read(FW13))
        self.assertEqual(aio_fw.check_target(path, read(path), 0x7398), [])

    def test_garbage_at_id_offset_is_not_treated_as_an_id(self):
        # the 1.2 image has 0x1A6F at PID_OFF: not a model id, must not be compared
        path = os.path.join(BIN, "fw7398_v1.2_V300C008.bin")
        self.assertIsNone(aio_fw.embedded_pid(read(path)))
        self.assertEqual(aio_fw.embedded_pid(read(FW13)), 0x7398)
        self.assertIsNone(aio_fw.embedded_pid(read(FW07)))


class Console(unittest.TestCase):
    def test_verify_runs_with_a_legacy_console_encoding(self):
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        p = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "aio_fw.py"), "verify", FW13],
                           capture_output=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))

    def test_utf8_console_fixes_a_cp1252_stream(self):
        old = sys.stdout
        sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        try:
            aio_fw.utf8_console()
            aio_fw.log("прошивка — ок")
        finally:
            sys.stdout = old


class Session(unittest.TestCase):
    def setUp(self):
        for name, value in (("PACKET_PAUSE_MS", 0), ("READ_TIMEOUT_MS", 60), ("POLL_S", 0.001)):
            old = getattr(aio_fw, name)
            setattr(aio_fw, name, value)
            self.addCleanup(setattr, aio_fw, name, old)

    def session(self, **kw):
        fakehid.state.device = fakehid.FakeDevice(**kw)
        fakehid.state.enumerate_fn = lambda vid, pid: [{"path": b"fake"}] if pid == aio_fw.PID else []
        return aio_fw.FWSession()

    def test_upload_succeeds_with_real_acks(self):
        s = self.session(responder=lambda pkt: [fakehid.b_reply(0x0B)] if pkt[1] == 0x0B else [])
        aio_fw.upload_firmware(s, b"\xAA" * 3000)
        self.assertEqual(len([w for w in s.h.writes if w[1] == 0x0B]), 3)

    def test_someone_elses_handshake_reply_is_not_an_ack(self):
        # another program polling 0x81 once a second must not count as upload ACKs
        s = self.session(responder=lambda pkt: [fakehid.a_reply(0x81, b"\0" * 7)] if pkt[1] == 0x0B else [])
        with self.assertRaises(RuntimeError):
            aio_fw.upload_firmware(s, b"\xAA" * 3000)

    def test_handshake_reply_before_the_ack_is_skipped(self):
        s = self.session(responder=lambda pkt: [fakehid.a_reply(0x81, b"\0" * 7), fakehid.b_reply(0x0B)]
                         if pkt[1] == 0x0B else [])
        aio_fw.upload_firmware(s, b"\xAA" * 2000)

    def test_idle_device_passes_the_other_client_check(self):
        s = self.session()
        aio_fw.ensure_no_other_client(s, listen_s=0.05)

    def test_traffic_we_did_not_ask_for_means_another_client(self):
        s = self.session(ambient=lambda: fakehid.a_reply(0x81, b"\0" * 7))
        with self.assertRaises(RuntimeError):
            aio_fw.ensure_no_other_client(s, listen_s=0.05)

    def test_device_in_bootloader_is_refused(self):
        s = self.session()
        fakehid.state.enumerate_fn = lambda vid, pid: [{"path": b"boot"}] if pid == aio_fw.BOOTLOADER_PID else []
        with self.assertRaises(RuntimeError):
            aio_fw.ensure_no_other_client(s, listen_s=0.01)


class Reboot(unittest.TestCase):
    def setUp(self):
        old = aio_fw.POLL_S
        aio_fw.POLL_S = 0.001
        self.addCleanup(setattr, aio_fw, "POLL_S", old)

    def run_with(self, presence):
        seq = iter(presence)
        last = [presence[-1]]

        def enum(vid, pid):
            if pid != aio_fw.PID:
                return []
            last[0] = next(seq, last[0])
            return [{"path": b"fake"}] if last[0] else []

        fakehid.state.enumerate_fn = enum
        return aio_fw.wait_reboot(None, watch_s=0.2)

    def test_back(self):
        self.assertEqual(self.run_with([True, False, False, True]), "back")

    def test_never_left(self):
        self.assertEqual(self.run_with([True]), "stayed")

    def test_left_and_never_returned(self):
        # used to be reported as success
        self.assertEqual(self.run_with([True, False]), "gone")


class Flash(unittest.TestCase):
    def test_device_that_does_not_come_back_is_reported_not_reopened(self):
        opened = []

        class S:
            def __init__(self):
                opened.append(self)

            def info(self):
                return ["x"]

            def discard_input(self, times=0):
                pass

            def close(self):
                pass

        patches = dict(FWSession=S, ensure_no_other_client=lambda s, **k: None,
                       upload_firmware=lambda s, d: None, active_firmware=lambda s: True,
                       wait_reboot=lambda s, **k: "gone",
                       PRE_ACTIVATE_PAUSE_S=0, POST_ACTIVATE_PAUSE_S=0)
        for k, v in patches.items():
            old = getattr(aio_fw, k)
            setattr(aio_fw, k, v)
            self.addCleanup(setattr, aio_fw, k, old)
        with self.assertRaises(SystemExit) as cm:
            aio_fw.do_flash(FW13)
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(len(opened), 1)

    def test_wrong_model_image_never_opens_the_device(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        data = bytearray(read(FW13))
        data[aio_fw.PID_OFF:aio_fw.PID_OFF + 2] = (0x739A).to_bytes(2, "little")
        path = os.path.join(tmp, "fw_pid739A.bin")
        with open(path, "wb") as f:
            f.write(data)

        def boom():
            raise AssertionError("device was opened")

        old = aio_fw.FWSession
        aio_fw.FWSession = boom
        self.addCleanup(setattr, aio_fw, "FWSession", old)
        with self.assertRaises(SystemExit) as cm:
            aio_fw.do_flash(path)
        self.assertEqual(cm.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
