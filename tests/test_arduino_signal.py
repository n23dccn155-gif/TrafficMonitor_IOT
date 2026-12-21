"""Protocol and API checks without an attached board."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import Client

from monitor.services.arduino_signal_service import ArduinoSignalService, parse_state


def test_parse_uno_state():
    assert parse_state("STATE ALL_RED_AFTER_A 31000 3000 40 2 3 20 2 6 AUTO 0\r\n") == {
        "phase": "ALL_RED_AFTER_A",
        "remaining_ms": 3000,
        "a_remaining_ms": 31000,
        "b_remaining_ms": 3000,
        "mode": "auto",
        "green_a": 40,
        "yellow_a": 2,
        "all_red_after_a": 3,
        "green_b": 20,
        "yellow_b": 2,
        "all_red_after_b": 6,
        "red_a": 31,
        "red_b": 51,
        "total_cycle_sec": 73,
        "has_pending": False,
    }
    assert parse_state("STATE ALL_RED_AFTER_B 6000 51000 40 2 3 20 2 6 AUTO 1\r\n") == {
        "phase": "ALL_RED_AFTER_B",
        "remaining_ms": 6000,
        "a_remaining_ms": 6000,
        "b_remaining_ms": 51000,
        "mode": "auto",
        "green_a": 40,
        "yellow_a": 2,
        "all_red_after_a": 3,
        "green_b": 20,
        "yellow_b": 2,
        "all_red_after_b": 6,
        "red_a": 31,
        "red_b": 51,
        "total_cycle_sec": 73,
        "has_pending": True,
    }
    assert parse_state("STATE ALL_YELLOW 0 0 15 3 2 15 3 2 MANUAL 0\r\n") == {
        "phase": "ALL_YELLOW",
        "remaining_ms": 0,
        "a_remaining_ms": 0,
        "b_remaining_ms": 0,
        "mode": "manual",
        "green_a": 15,
        "yellow_a": 3,
        "all_red_after_a": 2,
        "green_b": 15,
        "yellow_b": 3,
        "all_red_after_b": 2,
        "red_a": 22,
        "red_b": 22,
        "total_cycle_sec": 40,
        "has_pending": False,
    }
    # Legacy 8- and 11-token firmware responses must report a clear Vietnamese re-flash hint.
    with pytest.raises(ValueError, match="nạp lại"):
        parse_state("STATE A_GREEN 5000 5 2 5 2 AUTO")
    with pytest.raises(ValueError, match="nạp lại"):
        parse_state("STATE A_GREEN 5000 7000 5 2 7 5 2 7 AUTO")
    with pytest.raises(ValueError):
        parse_state("STATE A_GREEN 5000 5 2 5 2")


def test_arduino_api_accepts_all_yellow_phase():
    client = Client()
    with patch("monitor.views.ArduinoSignalService.get_instance") as get_service:
        service = get_service.return_value
        service.command.return_value = {
            "connected": True, "port": "COM3", "phase": "ALL_YELLOW",
            "remaining_ms": 0, "a_remaining_ms": 0, "b_remaining_ms": 0,
            "mode": "manual", "green_a": 15, "yellow_a": 3, "all_red_after_a": 2,
            "green_b": 15, "yellow_b": 3, "all_red_after_b": 2,
            "red_a": 22, "red_b": 22, "total_cycle_sec": 40, "has_pending": False,
        }
        response = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "manual", "phase": "ALL_YELLOW",
        }), content_type="application/json")
        assert response.status_code == 200
        assert response.json()["phase"] == "ALL_YELLOW"
        service.command.assert_called_once_with("MANUAL ALL_YELLOW")


def test_arduino_api_validates_before_sending():
    client = Client()
    with patch("monitor.views.ArduinoSignalService.get_instance") as get_service:
        service = get_service.return_value
        service.command.return_value = {
            "connected": True, "port": "COM3", "phase": "A_GREEN",
            "remaining_ms": 40000, "a_remaining_ms": 40000, "b_remaining_ms": 45000,
            "mode": "auto", "green_a": 40, "yellow_a": 2, "all_red_after_a": 3,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 6,
            "red_a": 31, "red_b": 51, "total_cycle_sec": 73, "has_pending": True,
        }
        response = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "auto",
            "green_a": 40, "yellow_a": 2, "all_red_after_a": 3,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 6,
            "apply_mode": "next_cycle",
        }), content_type="application/json")
        assert response.status_code == 200
        service.command.assert_called_once_with("AUTO 40 2 3 20 2 6 CYCLE")
        service.command.reset_mock()

        response_now = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "auto",
            "green_a": 40, "yellow_a": 2, "all_red_after_a": 0,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 0,
            "apply_mode": "immediate",
        }), content_type="application/json")
        assert response_now.status_code == 200
        service.command.assert_called_once_with("AUTO 40 2 0 20 2 0 NOW")
        service.command.reset_mock()

        response_restart = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "auto",
            "green_a": 40, "yellow_a": 2, "all_red_after_a": 3,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 6,
            "apply_mode": "restart",
        }), content_type="application/json")
        assert response_restart.status_code == 200
        service.command.assert_called_once_with("AUTO 40 2 3 20 2 6 RESET")
        service.command.reset_mock()

        bad_red_independent = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "auto",
            "green_a": 40, "yellow_a": 2, "all_red_after_a": 3,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 6,
            "red_a": 31,
        }), content_type="application/json")
        assert bad_red_independent.status_code == 400
        service.command.assert_not_called()

        bad_neg = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "auto",
            "green_a": 40, "yellow_a": 2, "all_red_after_a": -1,
            "green_b": 20, "yellow_b": 2, "all_red_after_b": 6,
        }), content_type="application/json")
        assert bad_neg.status_code == 400
        service.command.assert_not_called()

        bad = client.post("/api/arduino/signal/", data=json.dumps({
            "action": "manual", "phase": "A_GREEN;B_GREEN",
        }), content_type="application/json")
        assert bad.status_code == 400
        service.command.assert_not_called()


def test_arduino_api_blocks_nonlocal_client():
    response = Client(REMOTE_ADDR="192.168.1.5").get("/api/arduino/signal/")
    assert response.status_code == 403


def test_serial_service_uses_uno_state_and_stops_on_disconnect(monkeypatch):
    class FakeSerial:
        is_open = True

        def __init__(self, port, baudrate, timeout, write_timeout):
            assert (port, baudrate) == ("COM3", 9600)
            self.commands = []

        def reset_input_buffer(self):
            pass

        def write(self, data):
            self.commands.append(data.decode("ascii").strip())

        def readline(self):
            phase = "ALL_RED" if self.commands[-1] == "MANUAL ALL_RED" else "A_GREEN"
            return f"STATE {phase} 40000 45000 40 2 3 20 2 6 AUTO 0\n".encode("ascii")

        def close(self):
            self.is_open = False

    fake = FakeSerial
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *args, **kwargs: fake(*args, **kwargs)))
    monkeypatch.setattr("monitor.services.arduino_signal_service.time.sleep", lambda _: None)
    service = ArduinoSignalService()
    assert service.connect("com3")["phase"] == "A_GREEN"
    port = service._serial
    assert service.command("AUTO 40 2 3 20 2 6 CYCLE")["phase"] == "A_GREEN"
    assert service.disconnect()["connected"] is False
    assert port.commands == ["STATUS", "AUTO 40 2 3 20 2 6 CYCLE", "MANUAL ALL_RED"]
    assert port.is_open is False


def test_serial_service_ready_flag_and_unplugged_disconnect(monkeypatch):
    seen_connected_during_sleep = []

    class FakeSerial:
        is_open = True

        def __init__(self, port, baudrate, timeout, write_timeout):
            self.fail_write = False

        def reset_input_buffer(self):
            pass

        def write(self, data):
            if self.fail_write:
                raise OSError("Cable unplugged")

        def readline(self):
            return b"STATE A_GREEN 40000 45000 40 2 3 20 2 6 AUTO 0\n"

        def close(self):
            self.is_open = False

    service = ArduinoSignalService()

    def check_sleep(_seconds):
        seen_connected_during_sleep.append(service.is_connected())

    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *args, **kwargs: FakeSerial(*args, **kwargs)))
    monkeypatch.setattr("monitor.services.arduino_signal_service.time.sleep", check_sleep)

    service.connect("COM3")
    assert seen_connected_during_sleep == [False]
    assert service.is_connected() is True

    service._serial.fail_write = True
    res = service.disconnect()
    assert res["connected"] is False
    assert res["port"] is None
    assert "warning" in res
    assert service.is_connected() is False


def test_serial_service_close_oserror_does_not_mask_write_error(monkeypatch):
    class BrokenSerial:
        is_open = True

        def reset_input_buffer(self):
            pass

        def write(self, _data):
            raise OSError("Cable unplugged")

        def readline(self):
            return b""

        def close(self):
            raise OSError("Close handle invalid")

    service = ArduinoSignalService()
    service._serial = BrokenSerial()
    service._ready = True
    with pytest.raises(OSError, match="Cable unplugged"):
        service.command("STATUS")
    assert service._serial is None
    assert service.is_connected() is False


def test_validate_uno_command_matches_firmware_grammar():
    from monitor.services.arduino_signal_service import validate_uno_command

    assert validate_uno_command("STATUS") == "STATUS"
    assert validate_uno_command("MANUAL B_GREEN") == "MANUAL B_GREEN"
    for phase in ("A_GREEN", "A_YELLOW", "ALL_RED_AFTER_A", "B_GREEN", "B_YELLOW",
                  "ALL_RED_AFTER_B", "ALL_RED", "ALL_YELLOW"):
        assert validate_uno_command(f"MANUAL {phase}") == f"MANUAL {phase}"
    assert validate_uno_command("AUTO 40 2 3 20 2 6 CYCLE") == "AUTO 40 2 3 20 2 6 CYCLE"
    assert validate_uno_command("AUTO 40 2 0 20 2 0") == "AUTO 40 2 0 20 2 0"
    assert validate_uno_command("AUTO 1 1 0 1 1 0 RESET") == "AUTO 1 1 0 1 1 0 RESET"

    for bad in (
        "", "AUTO", "AUTO 40 2 3 20 2", "AUTO 40 2 3 20 2 6 EXTRA",
        "AUTO 40 2 3 20 2 6 BAD", "AUTO 0 2 3 20 2 6", "AUTO 40 31 3 20 2 6",
        "AUTO 40 2 61 20 2 6", "AUTO 40 2 -1 20 2 6", "AUTO 40 2 3 20 2 6; RESET",
        "MANUAL", "MANUAL A_GREEN;B_GREEN", "MANUAL UNKNOWN", "REBOOT",
    ):
        with pytest.raises(ValueError):
            validate_uno_command(bad)
    with pytest.raises(ValueError):
        validate_uno_command(None)


def test_serial_service_rejects_invalid_command_without_writing(monkeypatch):
    class FakeSerial:
        is_open = True

        def __init__(self, *args, **kwargs):
            self.commands = []

        def reset_input_buffer(self):
            pass

        def write(self, data):
            self.commands.append(data.decode("ascii").strip())

        def readline(self):
            return b"STATE A_GREEN 40000 45000 40 2 3 20 2 6 AUTO 0\n"

        def close(self):
            self.is_open = False

    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=lambda *a, **k: FakeSerial()))
    monkeypatch.setattr("monitor.services.arduino_signal_service.time.sleep", lambda _: None)
    service = ArduinoSignalService()
    service.connect("COM3")
    port = service._serial
    with pytest.raises(ValueError):
        service.command("MANUAL A_GREEN;B_GREEN")
    with pytest.raises(ValueError):
        service.command("AUTO 999 2 3 20 2 6 CYCLE")
    assert port.commands == ["STATUS"]
    assert service.is_connected() is True
