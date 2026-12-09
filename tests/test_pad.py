import threading
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import mock_pad
import mock_xbdm
from xbox360_mcp import ConsoleLock
from xbox360_mcp import pad as pad_mod
from xbox360_mcp.pad import Pad, PadError, button_names, fields, parse_state, sequence_line


@pytest.fixture
def fake():
    srv, port, state = mock_pad.serve(0)
    yield port, state
    srv.shutdown()


@pytest.fixture
def pad(fake):
    p = Pad("127.0.0.1", fake[0], timeout=2)
    yield p
    p.close()


@pytest.fixture
def server(monkeypatch, tmp_path, pad):
    import importlib

    srv_x, port = mock_xbdm.serve(0)
    monkeypatch.setenv("XBOX360_CACHE_DIR", str(tmp_path / "cache"))  # isolated lock files
    monkeypatch.setenv("XBOX360_HOST", "127.0.0.1")
    monkeypatch.setenv("XBOX360_PORT", str(port))
    srv = importlib.import_module("xbox360_mcp.server")
    monkeypatch.setattr(srv.cfg, "read_only", False)
    monkeypatch.setattr(srv, "pad", pad)
    yield srv
    srv.console_lock.release()
    srv_x.shutdown()


def test_names_fields_and_sequences():
    assert button_names("A + dpad_up") == "a+up"
    assert button_names(["b", "home", "b"]) == "b+guide"
    with pytest.raises(ValueError, match="unknown button 'z'"):
        button_names("z")
    assert fields() == "none"
    assert fields("a+b", left_stick=[-1, 1], rt=1) == "a+b rt=255 ls=-32768,32767"
    with pytest.raises(ValueError, match="between -1.0 and 1.0"):
        fields(left_stick=[2, 0])
    line, total = sequence_line([{"buttons": "a", "ms": 100}, {"ms": 50}, {"right_stick": [0, -0.5], "lt": 0.5, "ms": 300}])
    assert line == "seq a 100; none 50; lt=128 rs=0,-16384 300" and total == 450
    with pytest.raises(ValueError, match="unknown keys"):
        sequence_line([{"button": "a"}])
    with pytest.raises(ValueError, match="at most 64"):
        sequence_line([{"ms": 1}] * 65)
    with pytest.raises(ValueError, match="too long for one command"):
        sequence_line([{"buttons": "a+b+x+y+lb+rb+ls+rs", "left_stick": [1, 1], "right_stick": [1, 1], "lt": 1, "rt": 1}] * 30)


def test_parse_state():
    st = parse_state(
        "version=0.2.0 console=on auth=yes player=2 led=0x03 wifi=up ip=1.2.3.4 rssi=-40 buttons=0x1001 lt=255 rt=0 "
        "ls=32767,-32768 rs=0,0 rumble=200,10 rumble_last=7 seq=2/5 mounts=1 auths=1 wakes=0 uptime=9"
    )
    assert st["console"] == "on" and st["authenticated"] and st["player"] == 2
    assert st["buttons"] == ["up", "a"] and st["lt"] == 1.0 and st["left_stick"] == [1.0, -1.0]
    assert st["rumble"] == {"left": 200, "right": 10} and st["rumble_last_id"] == 7 and st["sequence"] == "2/5"


def test_pad_inputs_and_errors(pad, fake):
    _, fp = fake
    pad.hold("a+lb")
    assert pad.state()["buttons"] == ["lb", "a"]
    pad.release("lb")
    assert pad.state()["buttons"] == ["a"]
    pad.set("x", left_stick=[1, 0], lt=1)
    st = pad.state()
    assert st["buttons"] == ["x"] and st["left_stick"] == [1.0, 0.0] and st["lt"] == 1.0
    pad.stick("r", 0, 1)
    assert pad.state()["right_stick"] == [0.0, 1.0]
    assert pad.sequence([{"buttons": "a", "ms": 100}, {"ms": 20}]) == 120
    assert fp.history[-1] == "seq a 100; none 20"
    fp.console = "suspended"
    with pytest.raises(PadError, match="console is off"):
        pad.press("a")


def test_pad_rumble_history_and_wait(pad, fake):
    _, fp = fake
    assert pad.rumble(0)["events"] == []
    fp.rumble_from_console(255, 0)
    fp.rumble_from_console(0, 0)
    r = pad.rumble(0)
    assert [(e.id, e.left, e.right) for e in r["events"]] == [(1, 255, 0), (2, 0, 0)] and r["last_id"] == 2
    assert pad.rumble(2)["events"] == []
    threading.Timer(0.3, fp.rumble_from_console, (40, 80)).start()
    t0 = time.monotonic()
    r = pad.wait_rumble(2, timeout=3)
    assert 0.2 < time.monotonic() - t0 < 2 and r["events"][0].left == 40
    assert pad.wait_rumble(3, timeout=0.2)["events"] == []


def test_pad_power_off_then_on(pad, fake):
    _, fp = fake
    r = pad.power_off(timeout=10)
    assert r["result"] == "console off" and fp.console == "suspended"
    assert fp.history[-3].startswith("seq guide 2500;") or any(h.startswith("seq guide 2500;") for h in fp.history)
    r = pad.power_on(timeout=10)
    assert r["result"] == "console on" and r["state"]["authenticated"] and fp.wakes == 1
    assert pad.power_on(timeout=5)["result"] == "already on"


def test_pad_unreachable():
    with pytest.raises(pad_mod.PadUnreachable, match="unreachable"):
        Pad("127.0.0.1", 1, timeout=0.5).state()


def test_server_pad_tools(server, fake):
    _, fp = fake
    st = server.xbox_pad_state()
    assert st["console"] == "on" and st["player"] == 1

    threading.Timer(0.05, fp.rumble_from_console, (180, 60)).start()
    r = server.xbox_pad("press", buttons="a", ms=200)
    assert r["done"] == "press" and fp.history[-3:][0].startswith("press a 200")
    assert r["rumble"]["events"][0].endswith(" 180,60")  # vibration caused by the press is reported

    server.xbox_pad("move", left_stick=[0, 1], rt=0.5)
    assert "stick l 0 32767" in fp.history and "trigger r 128" in fp.history
    r = server.xbox_pad("sequence", steps=[{"buttons": "b", "ms": 50}, {"ms": 50}])
    assert "sequence" not in r["state"] and r["state"]["console"] == "on"
    with pytest.raises(ToolError, match="press needs buttons"):
        server.xbox_pad("press")

    rid = server.xbox_pad_state()["rumble_last_id"]
    threading.Timer(0.2, fp.rumble_from_console, (0, 0)).start()
    r = server.xbox_pad_rumble(since_id=rid, wait_seconds=3)
    assert r["events"][0].endswith(" 0,0") and r["next_since_id"] == rid + 1
    assert server.xbox_pad_rumble(since_id=rid + 1, wait_seconds=0.2)["timed_out"]

    assert server.xbox_power("off", timeout_seconds=10)["result"] == "console off"
    assert server.xbox_power("on", timeout_seconds=10)["result"] == "console on"


def test_server_pad_respects_lock_and_read_only(server, fake, monkeypatch):
    _, fp = fake
    other = ConsoleLock("127.0.0.1", owner="other session")
    other.acquire("their test")
    try:
        with pytest.raises(ToolError, match="Console reserved by other session"):
            server.xbox_pad("press", buttons="a")
        with pytest.raises(ToolError, match="Console reserved by other session"):
            server.xbox_power("off")
        assert server.xbox_pad_state()["console"] == "on"  # reading is always allowed
    finally:
        other.release()
    monkeypatch.setattr(server.cfg, "read_only", True)
    with pytest.raises(ToolError, match="read-only mode"):
        server.xbox_pad("neutral")
    assert not any(h.startswith(("press", "neutral", "seq guide")) for h in fp.history)


def test_cli_pad_commands(fake, monkeypatch, tmp_path, capsys):
    from xbox360_mcp import cli

    port, fp = fake
    monkeypatch.setenv("XBOX360_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(pad_mod, "TCP_PORT", port)
    monkeypatch.setattr(pad_mod.Pad.__init__, "__defaults__", (None, port, 2.0))
    assert cli.main(["--host", "127.0.0.1", "pad", "--pad-host", "127.0.0.1", "press", "a", "50"]) == 0
    assert fp.history[-1] == "press a 50"
    assert cli.main(["--host", "127.0.0.1", "pad", "--pad-host", "127.0.0.1", "log"]) == 0
    assert "xsm3: authenticated" in capsys.readouterr().out.splitlines()[-1]
    other = ConsoleLock("127.0.0.1", owner="other session")
    other.acquire("their test")
    try:
        assert cli.main(["--host", "127.0.0.1", "pad", "--pad-host", "127.0.0.1", "press", "b"]) == 4
        assert cli.main(["--host", "127.0.0.1", "pad", "--pad-host", "127.0.0.1", "state"]) == 0
    finally:
        other.release()
