"""Client for xbox360-pad: a Raspberry Pi Pico W plugged into the console's USB port that the
Xbox 360 sees as a genuine wired controller, driven over Wi-Fi (TCP 3600, text lines; UDP 3601
discovery). Firmware and protocol: the xbox360-pad project (README, "Protocol").

Everything a real pad does: buttons, D-pad, Guide, sticks, triggers, exact multi-step sequences
timed by the Pico itself, the console's vibration (rumble) commands, and power on (wake from
standby) / off (Guide hold menu).
"""

from __future__ import annotations

import os
import select
import socket
import threading
import time
from dataclasses import dataclass

TCP_PORT = 3600
UDP_PORT = 3601

BUTTONS = ("a", "b", "x", "y", "lb", "rb", "ls", "rs", "start", "back", "guide", "up", "down", "left", "right")
_ALIASES = {
    "dpad_up": "up", "dpad_down": "down", "dpad_left": "left", "dpad_right": "right",
    "home": "guide", "select": "back", "view": "back", "menu": "start", "l3": "ls", "r3": "rs",
}
# Report bit order (state "buttons=0x....").
_BITS = {"up": 0, "down": 1, "left": 2, "right": 3, "start": 4, "back": 5, "ls": 6, "rs": 7,
         "lb": 8, "rb": 9, "guide": 10, "a": 12, "b": 13, "x": 14, "y": 15}

LINE_MAX = 1023        # firmware command line limit
SEQ_MAX_STEPS = 64
SEQ_MAX_MS = 600_000
PRESS_MAX_MS = 30_000

# Power off: hold Guide -> "Turn off console?" (cursor on Cancel) -> Up -> A. Checked on a Slim
# with the 2026 dashboard / Aurora; the dialog is the same in games (Guide is system-wide).
POWER_OFF_SEQ = "guide 2500; none 1500; up 100; none 600; a 100"


class PadError(Exception):
    """The pad answered `err ...` or is not reachable."""


class PadUnreachable(PadError):
    pass


def discover(timeout: float = 1.5) -> list[tuple[str, str]]:
    """Find pads on the LAN: [(ip, firmware version)]. Broadcasts from every local address, since
    with several adapters (VPN, VM) a limited broadcast only leaves through one of them."""
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    except socket.gaierror:
        addrs = set()
    socks = []
    for ip in sorted(a for a in addrs if not a.startswith("127.")) or ["0.0.0.0"]:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            s.bind((ip, 0))
            s.sendto(b"xbox360-pad?", ("255.255.255.255", UDP_PORT))
            socks.append(s)
        except OSError:
            s.close()
    found: dict[str, str] = {}
    deadline = time.monotonic() + timeout
    try:
        while socks and (left := deadline - time.monotonic()) > 0:
            for s in select.select(socks, [], [], left)[0]:
                data, addr = s.recvfrom(128)
                parts = data.decode(errors="replace").split()
                if parts and parts[0] == "xbox360-pad":
                    found[addr[0]] = " ".join(parts[2:])
    finally:
        for s in socks:
            s.close()
    return sorted(found.items())


def button_names(buttons) -> str:
    """"a+b", "A B", ["a", "dpad_up"]... -> "a+up" (validated)."""
    if buttons is None:
        return ""
    if isinstance(buttons, str):
        items = buttons.replace(",", "+").replace(" ", "+").split("+")
    else:
        items = list(buttons)
    out = []
    for b in items:
        b = str(b).strip().lower()
        if not b:
            continue
        b = _ALIASES.get(b, b)
        if b not in _BITS:
            raise ValueError(f"unknown button {b!r}; buttons: {' '.join(BUTTONS)}")
        if b not in out:
            out.append(b)
    return "+".join(out)


def decode_buttons(mask: int) -> list[str]:
    return [name for name, bit in _BITS.items() if mask & (1 << bit)]


def _axis(v: float, name: str) -> int:
    """Stick axis: -1.0..1.0 -> -32768..32767 (y up is positive)."""
    v = float(v)
    if not -1.0 <= v <= 1.0:
        raise ValueError(f"{name} must be between -1.0 and 1.0, got {v}")
    return max(-32768, min(32767, round(v * 32767))) if v > -1.0 else -32768


def _trigger(v: float, name: str) -> int:
    """Trigger: 0.0..1.0 -> 0..255."""
    v = float(v)
    if not 0.0 <= v <= 1.0:
        raise ValueError(f"{name} must be between 0.0 and 1.0, got {v}")
    return round(v * 255)


def fields(buttons=None, left_stick=None, right_stick=None, lt=None, rt=None) -> str:
    """Absolute pad state as firmware fields ("a+b lt=255 ls=0,32767"). Sticks are (x, y) in
    -1.0..1.0, triggers 0.0..1.0; anything not given is released / centred."""
    parts = []
    names = button_names(buttons)
    if names:
        parts.append(names)
    if lt:
        parts.append(f"lt={_trigger(lt, 'lt')}")
    if rt:
        parts.append(f"rt={_trigger(rt, 'rt')}")
    for key, stick in (("ls", left_stick), ("rs", right_stick)):
        if stick is not None:
            x, y = stick
            parts.append(f"{key}={_axis(x, key + '.x')},{_axis(y, key + '.y')}")
    return " ".join(parts) or "none"


def sequence_line(steps: list[dict]) -> tuple[str, int]:
    """[{"buttons": "a", "ms": 100}, {"ms": 50}, {"left_stick": [1, 0], "lt": 1, "ms": 300}]
    -> ("seq a 100; none 50; lt=255 ls=32767,0 300", total_ms)."""
    if not steps:
        raise ValueError("steps is empty")
    if len(steps) > SEQ_MAX_STEPS:
        raise ValueError(f"at most {SEQ_MAX_STEPS} steps")
    out, total = [], 0
    for i, st in enumerate(steps, 1):
        unknown = set(st) - {"buttons", "left_stick", "right_stick", "lt", "rt", "ms"}
        if unknown:
            raise ValueError(f"step {i}: unknown keys {sorted(unknown)}")
        ms = int(st.get("ms", 100))
        if not 1 <= ms <= PRESS_MAX_MS:
            raise ValueError(f"step {i}: ms must be 1..{PRESS_MAX_MS}")
        out.append(f"{fields(st.get('buttons'), st.get('left_stick'), st.get('right_stick'), st.get('lt'), st.get('rt'))} {ms}")
        total += ms
    if total > SEQ_MAX_MS:
        raise ValueError(f"sequence longer than {SEQ_MAX_MS // 1000} s")
    line = "seq " + "; ".join(out)
    if len(line) > LINE_MAX:
        raise ValueError(f"sequence too long for one command ({len(line)} > {LINE_MAX} characters): split it")
    return line, total


def _num(v: str):
    try:
        return int(v, 0)
    except ValueError:
        return v


def parse_state(payload: str) -> dict:
    raw = dict(kv.split("=", 1) for kv in payload.split() if "=" in kv)
    pair = lambda s: tuple(int(p) for p in s.split(","))  # noqa: E731
    lx, ly = pair(raw.get("ls", "0,0"))
    rx, ry = pair(raw.get("rs", "0,0"))
    rl, rr = pair(raw.get("rumble", "0,0"))
    mask = int(raw.get("buttons", "0"), 16)
    return {
        "console": raw.get("console"),                 # off | on | suspended (= console in standby)
        "authenticated": raw.get("auth") == "yes",     # the console accepted the pad (inputs count)
        "player": int(raw.get("player", 0)) or None,   # 1-4 from the last LED pattern; a plugin may reassign the slot without it
        "buttons": decode_buttons(mask),
        "left_stick": [round(lx / 32767, 3), round(ly / 32767, 3)],
        "right_stick": [round(rx / 32767, 3), round(ry / 32767, 3)],
        "lt": round(int(raw.get("lt", 0)) / 255, 3),
        "rt": round(int(raw.get("rt", 0)) / 255, 3),
        "rumble": {"left": rl, "right": rr},           # 0-255, left = large motor, right = small
        "rumble_last_id": int(raw.get("rumble_last", 0)),
        "sequence": raw.get("seq", "idle"),
        "firmware": raw.get("version"),
        "wifi_rssi": _num(raw.get("rssi", "0")),
        "uptime_s": _num(raw.get("uptime", "0")),
        "counters": {k: _num(raw[k]) for k in ("mounts", "auths", "wakes") if k in raw},
    }


@dataclass
class RumbleEvent:
    id: int
    t_ms: int     # Pico clock
    left: int
    right: int

    def to_dict(self, now_ms: int) -> dict:
        return {"id": self.id, "left": self.left, "right": self.right, "ago_s": round((now_ms - self.t_ms) / 1000, 3)}


def parse_rumble(payload: str) -> dict:
    head, events = {}, []
    for tok in payload.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            head[k] = v
        else:
            i, t, l, r = (int(p) for p in tok.split(":"))
            events.append(RumbleEvent(i, t, l, r))
    cl, cr = (int(p) for p in head.get("cur", "0,0").split(","))
    return {"now_ms": int(head.get("now", 0)), "last_id": int(head.get("last", 0)), "current": {"left": cl, "right": cr},
            "lost": head.get("lost") == "1", "events": events}


class Pad:
    """One persistent TCP connection to the pad (reconnects by itself). Thread-safe."""

    def __init__(self, host: str | None = None, port: int = TCP_PORT, timeout: float = 3.0):
        self._host = host or os.environ.get("XBOX360_PAD_HOST") or None
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._lock = threading.RLock()

    @property
    def host(self) -> str:
        if not self._host:
            found = discover()
            if not found:
                raise PadUnreachable(
                    "No xbox360-pad found on the LAN (UDP discovery). Is the Pico W powered (plugged into the "
                    "console) and on Wi-Fi? Set XBOX360_PAD_HOST to its IP to skip discovery."
                )
            self._host = found[0][0]
        return self._host

    def close(self) -> None:
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock, self._buf = None, b""

    def _connect(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            self._sock = None
            raise PadUnreachable(f"xbox360-pad unreachable at {self._host}:{self.port}: {e}") from None
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buf = b""

    def _roundtrip(self, line: str) -> str:
        self._sock.sendall(line.encode() + b"\n")
        while b"\n" not in self._buf:
            chunk = self._sock.recv(8192)
            if not chunk:
                raise ConnectionError("pad closed the connection")
            self._buf += chunk
        reply, self._buf = self._buf.split(b"\n", 1)
        return reply.decode(errors="replace").strip()

    def command(self, line: str) -> str:
        """Send one firmware command; returns the text after "ok ", raises PadError on "err ..."."""
        with self._lock:
            for attempt in (1, 2):
                if not self._sock:
                    self._connect()
                try:
                    reply = self._roundtrip(line)
                    break
                except (OSError, ConnectionError) as e:
                    self.close()
                    if attempt == 2:
                        raise PadUnreachable(f"xbox360-pad at {self._host}: {e}") from None
        if reply.startswith("err"):
            raise PadError(f"pad refused {line.split()[0]!r}: {reply[4:]}")
        return reply[3:] if reply.startswith("ok ") else reply[2:].strip()

    # -- reading -------------------------------------------------------------------------------
    def state(self) -> dict:
        return parse_state(self.command("state"))

    def rumble(self, since_id: int = 0) -> dict:
        return parse_rumble(self.command(f"rumble {int(since_id)}"))

    def wait_rumble(self, since_id: int, timeout: float, poll: float = 0.05) -> dict:
        """Wait until the console sends a rumble change with id > since_id (or timeout)."""
        deadline = time.monotonic() + timeout
        while True:
            r = self.rumble(since_id)
            if r["events"] or time.monotonic() >= deadline:
                return r
            time.sleep(poll)

    def log(self) -> list[str]:
        return [l for l in self.command("log").split("|") if l]

    # -- inputs --------------------------------------------------------------------------------
    def press(self, buttons, ms: int = 100) -> str:
        return self.command(f"press {button_names(buttons)} {int(ms)}")

    def hold(self, buttons) -> str:
        return self.command(f"hold {button_names(buttons)}")

    def release(self, buttons=None) -> str:
        names = button_names(buttons)
        return self.command(f"release {names or 'all'}")

    def stick(self, which: str, x: float, y: float) -> str:
        return self.command(f"stick {which} {_axis(x, 'x')} {_axis(y, 'y')}")

    def trigger(self, which: str, value: float) -> str:
        return self.command(f"trigger {which} {_trigger(value, which + 't')}")

    def set(self, buttons=None, left_stick=None, right_stick=None, lt=None, rt=None) -> str:
        return self.command("set " + fields(buttons, left_stick, right_stick, lt, rt))

    def sequence(self, steps: list[dict]) -> int:
        line, total = sequence_line(steps)
        self.command(line)
        return total

    def stop(self) -> str:
        return self.command("seq stop")

    def neutral(self) -> str:
        return self.command("neutral")

    def wait_idle(self, timeout: float) -> dict:
        """Wait for a sequence / timed press to end; returns the last state."""
        deadline = time.monotonic() + timeout
        while True:
            st = self.state()
            if st["sequence"] == "idle" or time.monotonic() >= deadline:
                return st
            time.sleep(0.05)

    # -- power ---------------------------------------------------------------------------------
    def wake(self) -> str:
        return self.command("wake")

    def power_on(self, timeout: float = 60) -> dict:
        """Wake the console from standby, then wait until it has enumerated and accepted the pad."""
        st = self.state()
        if st["console"] == "on" and st["authenticated"]:
            return {"result": "already on", "state": st}
        if st["console"] != "on":
            self.wake()
        return self._wait_power(lambda s: s["console"] == "on" and s["authenticated"], timeout, "on")

    def power_off(self, timeout: float = 30) -> dict:
        """Turn the console off as a player would: hold Guide, choose "Turn off console"."""
        st = self.state()
        if st["console"] != "on":
            return {"result": f"already off (console={st['console']})", "state": st}
        if not st["authenticated"]:
            raise PadError("the console has not accepted the pad (auth=no): its inputs are ignored, cannot turn it off")
        self.command("seq " + POWER_OFF_SEQ)
        return self._wait_power(lambda s: s["console"] != "on", timeout, "off")

    def _wait_power(self, done, timeout: float, what: str) -> dict:
        t0 = time.monotonic()
        while True:
            try:
                st = self.state()
            except PadUnreachable:
                st = None  # a reboot of the pad is not expected, but Wi-Fi can drop for a moment
            if st and done(st):
                return {"result": f"console {what}", "seconds": round(time.monotonic() - t0, 1), "state": st}
            if time.monotonic() - t0 >= timeout:
                raise PadError(f"console not {what} after {timeout:g} s (last state: {st})")
            time.sleep(0.25)
