"""Fake xbox360-pad firmware (protocol of firmware 0.2.0) for the tests.

Simulates the console too: `wake` turns it on (enumerated + authenticated after a short delay),
the power-off sequence (guide hold, up, a) turns it off, and tests inject rumble with `rumble_from_console`.
"""

from __future__ import annotations

import socketserver
import threading
import time

BITS = {"up": 0, "down": 1, "left": 2, "right": 3, "start": 4, "back": 5, "ls": 6, "rs": 7,
        "lb": 8, "rb": 9, "guide": 10, "a": 12, "b": 13, "x": 14, "y": 15}


class FakePad:
    def __init__(self):
        self.t0 = time.monotonic()
        self.console = "on"
        self.auth = True
        self.led = 0x02
        self.lock = threading.RLock()
        self.neutral()
        self.rumble_lr = (0, 0)
        self.rumble_events: list[tuple[int, int, int, int]] = []
        self.wakes = 0
        self.history: list[str] = []   # every command line received
        self.seq_until = 0.0
        self.boot_delay = 0.2          # wake -> console on + auth

    def ms(self) -> int:
        return int((time.monotonic() - self.t0) * 1000)

    def neutral(self):
        self.buttons, self.lt, self.rt, self.ls, self.rs = 0, 0, 0, (0, 0), (0, 0)

    def rumble_from_console(self, left: int, right: int):
        with self.lock:
            if (left, right) != self.rumble_lr:
                self.rumble_lr = (left, right)
                self.rumble_events.append((len(self.rumble_events) + 1, self.ms(), left, right))

    def _mask(self, names: str) -> int:
        m = 0
        for n in names.split("+"):
            if n not in BITS:
                raise KeyError(n)
            m |= 1 << BITS[n]
        return m

    def _parse_fields(self, toks):
        b, lt, rt, ls, rs = 0, 0, 0, (0, 0), (0, 0)
        for t in toks:
            if t.startswith(("lt=", "rt=")):
                v = int(t[3:])
                assert 0 <= v <= 255
                lt, rt = (v, rt) if t[0] == "l" else (lt, v)
            elif t.startswith(("ls=", "rs=")):
                xy = tuple(int(p) for p in t[3:].split(","))
                ls, rs = (xy, rs) if t[0] == "l" else (ls, xy)
            elif t != "none":
                b |= self._mask(t)
        return b, lt, rt, ls, rs

    def run(self, line: str) -> str:
        with self.lock:
            self.history.append(line)
            cmd, _, rest = line.partition(" ")
            a = rest.split()
            on = self.console == "on"
            try:
                if cmd == "state":
                    seq = "1/1" if time.monotonic() < self.seq_until else "idle"
                    return (f"ok version=0.2.0 console={self.console} auth={'yes' if self.auth else 'no'} "
                            f"player={1 if self.auth else 0} led=0x{self.led:02x} wifi=up ip=127.0.0.1 rssi=-40 "
                            f"buttons=0x{self.buttons:04x} lt={self.lt} rt={self.rt} ls={self.ls[0]},{self.ls[1]} "
                            f"rs={self.rs[0]},{self.rs[1]} rumble={self.rumble_lr[0]},{self.rumble_lr[1]} "
                            f"rumble_last={len(self.rumble_events)} seq={seq} mounts=1 auths=1 wakes={self.wakes} uptime=5")
                if cmd == "rumble":
                    since = int(a[0]) if a else 0
                    ev = [e for e in self.rumble_events if e[0] > since]
                    tail = "".join(f" {i}:{t}:{l}:{r}" for i, t, l, r in ev)
                    return (f"ok now={self.ms()} last={len(self.rumble_events)} cur={self.rumble_lr[0]},{self.rumble_lr[1]} "
                            f"lost=0 n={len(ev)}{tail}")
                if cmd == "wake":
                    if on:
                        return "err console is already on"
                    self.wakes += 1
                    threading.Timer(self.boot_delay, self._boot).start()
                    return "ok wake sent"
                if cmd == "log":
                    return "ok [0.000] xbox360-pad 0.2.0 starting|[1.000] xsm3: authenticated"
                if cmd in ("press", "hold", "set", "seq", "stick", "trigger") and not on:
                    return "err console is off (use wake)"
                if cmd == "press":
                    self.buttons |= self._mask(a[0])
                elif cmd == "hold":
                    self.buttons |= self._mask(a[0])
                elif cmd == "release":
                    self.buttons = 0 if not a or a[0] == "all" else self.buttons & ~self._mask(a[0])
                elif cmd == "stick":
                    xy = (int(a[1]), int(a[2]))
                    if a[0] == "l":
                        self.ls = xy
                    else:
                        self.rs = xy
                elif cmd == "trigger":
                    if a[0] == "l":
                        self.lt = int(a[1])
                    else:
                        self.rt = int(a[1])
                elif cmd == "neutral":
                    self.neutral()
                elif cmd == "set":
                    self.buttons, self.lt, self.rt, self.ls, self.rs = self._parse_fields(a)
                elif cmd == "seq":
                    if rest.strip() == "stop":
                        self.neutral()
                        return "ok seq stopped"
                    steps = [s.split() for s in rest.split(";") if s.strip()]
                    total = 0
                    for s in steps:
                        self._parse_fields(s[:-1])
                        total += int(s[-1])
                    self.seq_until = time.monotonic() + total / 1000
                    if rest.replace(" ", "").startswith("guide2500;"):
                        threading.Timer(total / 1000, self._power_off).start()
                    return f"ok seq {len(steps)} steps {total} ms"
                else:
                    return "err unknown command (try help)"
            except (KeyError, ValueError, IndexError, AssertionError):
                return "err bad arguments"
            return f"ok {cmd}"

    def _boot(self):
        with self.lock:
            self.console, self.auth = "on", True

    def _power_off(self):
        with self.lock:
            self.console, self.auth = "suspended", True
            self.rumble_from_console(0, 0)


def serve(port: int = 0):
    pad = FakePad()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            for raw in self.rfile:
                line = raw.decode().strip()
                if line:
                    self.wfile.write((pad.run(line) + "\n").encode())

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1], pad
