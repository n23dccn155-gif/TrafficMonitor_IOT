"""One USB Serial owner for the Uno traffic lights in the Django process."""
from __future__ import annotations

import re
import threading
import time


from src.traffic_monitor.traffic_rules.schemas import VALID_SIGNAL_PHASES

PHASES = set(VALID_SIGNAL_PHASES)
PORT_PATTERN = re.compile(r"COM[1-9][0-9]*\Z", re.IGNORECASE)
AUTO_MODES = {"CYCLE", "NOW", "RESET"}
# Firmware traffic_signal.ino rejects anything outside these limits.
AUTO_LIMITS = ((1, 300), (1, 30), (0, 60), (1, 300), (1, 30), (0, 60))


def validate_uno_command(command: str) -> str:
    """Reject a command the firmware cannot parse before it reaches the Serial port.

    Keeps the Uno protocol in one place: STATUS, AUTO with six durations and an
    optional CYCLE/NOW/RESET token, or MANUAL with a supported phase.
    """
    if not isinstance(command, str):
        raise ValueError("Lệnh Arduino phải là chuỗi")
    parts = command.strip().split()
    if parts == ["STATUS"]:
        return "STATUS"
    if parts and parts[0] == "MANUAL":
        if len(parts) != 2 or parts[1] not in PHASES:
            raise ValueError("Lệnh MANUAL không hợp lệ")
        return " ".join(parts)
    if parts and parts[0] == "AUTO":
        if len(parts) not in (7, 8):
            raise ValueError("AUTO cần đúng sáu thời lượng và một chế độ tùy chọn")
        if len(parts) == 8 and parts[7] not in AUTO_MODES:
            raise ValueError("Chế độ AUTO phải là CYCLE, NOW hoặc RESET")
        for token, (lower, upper) in zip(parts[1:7], AUTO_LIMITS):
            if not token.isdigit():
                raise ValueError("Thời lượng AUTO phải là số nguyên không âm")
            if not lower <= int(token) <= upper:
                raise ValueError(f"Thời lượng AUTO phải nằm trong {lower}-{upper} giây")
        return " ".join(parts)
    raise ValueError(f"Lệnh Arduino không hợp lệ: {command[:60]}")


def parse_state(line: str) -> dict:
    parts = line.strip().split()
    if (
        len(parts) != 12
        or parts[0] != "STATE"
        or parts[1] not in PHASES
        or parts[10] not in {"AUTO", "MANUAL"}
        or parts[11] not in {"0", "1"}
    ):
        if len(parts) in (8, 11) and parts[0] == "STATE":
            raise ValueError(
                f"Firmware Arduino Uno đang ở phiên bản cũ ({len(parts)} trường). "
                "Vui lòng nạp lại file arduino/traffic_signal/traffic_signal.ino."
            )
        raise ValueError(f"Invalid Uno response: {line[:80]}")
    (
        a_rem_ms,
        b_rem_ms,
        green_a,
        yellow_a,
        all_red_after_a,
        green_b,
        yellow_b,
        all_red_after_b,
    ) = map(int, parts[2:10])
    if (
        min(
            a_rem_ms,
            b_rem_ms,
            green_a,
            yellow_a,
            all_red_after_a,
            green_b,
            yellow_b,
            all_red_after_b,
        )
        < 0
    ):
        raise ValueError("Invalid negative Uno timing")
    red_a = all_red_after_a + green_b + yellow_b + all_red_after_b
    red_b = all_red_after_b + green_a + yellow_a + all_red_after_a
    total_cycle = green_a + yellow_a + all_red_after_a + green_b + yellow_b + all_red_after_b
    return {
        "phase": parts[1],
        "remaining_ms": min(a_rem_ms, b_rem_ms),
        "a_remaining_ms": a_rem_ms,
        "b_remaining_ms": b_rem_ms,
        "mode": parts[10].lower(),
        "green_a": green_a,
        "yellow_a": yellow_a,
        "all_red_after_a": all_red_after_a,
        "green_b": green_b,
        "yellow_b": yellow_b,
        "all_red_after_b": all_red_after_b,
        "red_a": red_a,
        "red_b": red_b,
        "total_cycle_sec": total_cycle,
        "has_pending": parts[11] == "1",
    }


class ArduinoSignalService:
    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.RLock()
        self._serial = None
        self._ready = False
        self.port = None
        self.last_state = None

    @classmethod
    def get_instance(cls):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def is_connected(self) -> bool:
        return self._ready and self._serial is not None

    def _close(self):
        self._ready = False
        if self._serial is not None:
            try:
                self._serial.close()
            except OSError:
                pass
            finally:
                self._serial = None
        self.last_state = None

    def disconnect(self):
        with self._lock:
            warning = None
            if self._serial is not None:
                try:
                    self._exchange("MANUAL ALL_RED")
                except (ConnectionError, OSError) as exc:
                    warning = str(exc)
            self._close()
            self.port = None
            result = {"connected": False, "port": None}
            if warning:
                result["warning"] = warning
            return result

    def connect(self, port: str):
        if not isinstance(port, str) or not PORT_PATTERN.fullmatch(port):
            raise ValueError("Port must be COM followed by a positive number, e.g. COM3")
        with self._lock:
            self._close()
            import serial
            self._serial = serial.Serial(port.upper(), 9600, timeout=0.8, write_timeout=0.8)
            self.port = port.upper()
            try:
                time.sleep(2)  # Uno resets when USB Serial is opened.
                self._serial.reset_input_buffer()
                state = self._exchange("STATUS")
                self._ready = True
                return state
            except Exception:
                self._close()
                self.port = None
                raise

    def _exchange(self, command: str):
        command = validate_uno_command(command)
        if self._serial is None or not self._serial.is_open:
            self._close()
            raise ConnectionError("Arduino is not connected")
        try:
            self._serial.reset_input_buffer()
            self._serial.write((command + "\n").encode("ascii"))
            line = self._serial.readline().decode("ascii", errors="replace").strip()
            try:
                state = parse_state(line)
            except ValueError as exc:
                raise ConnectionError(str(exc)) from exc
            self.last_state = state
            return {"connected": True, "port": self.port, **state}
        except Exception:
            self._close()
            raise

    def status(self):
        with self._lock:
            if self._serial is None:
                return {"connected": False, "port": self.port}
            return self._exchange("STATUS")

    @staticmethod
    def available_ports():
        from serial.tools import list_ports
        return [{"port": item.device, "description": item.description}
                for item in list_ports.comports()]

    def command(self, command: str):
        with self._lock:
            return self._exchange(command)
