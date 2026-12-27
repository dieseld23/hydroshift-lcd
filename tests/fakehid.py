"""A stand-in for the `hid` module so the tools can be tested without hardware.

Install with `fakehid.install()` before importing a tool. Tests then set
`fakehid.state.device` (what hid.Device() returns) and
`fakehid.state.enumerate_fn` (what hid.enumerate() returns).
"""
import collections
import sys
import time
import types


class FakeDevice:
    """Records writes; answers via `responder(packet) -> [reply, ...]`.
    `ambient` is a callable returning a report (or None) for every read with an
    empty inbox; use it to simulate another program polling the device."""

    def __init__(self, responder=None, ambient=None, read_delay_s=0.001):
        self.writes = []
        self.inbox = collections.deque()
        self.responder = responder
        self.ambient = ambient
        self.read_delay_s = read_delay_s
        self.closed = False

    def write(self, data):
        data = bytes(data)
        self.writes.append(data)
        if self.responder:
            for r in self.responder(data) or []:
                self.inbox.append(bytes(r))
        return len(data)

    def read(self, size, timeout=None):
        if self.inbox:
            return self.inbox.popleft()[:size]
        if self.ambient:
            r = self.ambient()
            if r:
                return bytes(r)[:size]
        time.sleep(self.read_delay_s)
        return b""

    def close(self):
        self.closed = True


class _State:
    device = None
    enumerate_fn = staticmethod(lambda vid, pid: [{"path": b"fake"}])


state = _State()


def _device(vid=None, pid=None, path=None):
    if state.device is None:
        raise OSError("no fake device configured")
    return state.device


def _enumerate(vid=0, pid=0):
    return state.enumerate_fn(vid, pid)


def install():
    mod = types.ModuleType("hid")
    mod.Device = _device
    mod.enumerate = _enumerate
    sys.modules["hid"] = mod
    return mod


# --- report builders --------------------------------------------------------

def a_reply(cmd, payload=b""):
    r = bytearray(64)
    r[0], r[1], r[5] = 0x01, cmd, len(payload)
    r[6:6 + len(payload)] = payload
    return bytes(r)


def b_reply(cmd, payload=b"", size=512):
    r = bytearray(size)
    r[0], r[1] = 0x02, cmd
    r[9:11] = len(payload).to_bytes(2, "big")
    r[11:11 + len(payload)] = payload
    return bytes(r)
