"""Control an enclosure fan using the BBB SHT3X and Web Relay."""

import hashlib
import hmac
import math
import os
import socket
import sys
import time

# Example thresholds. Set UNIT to "C" or "F" and enter both in that unit.
UNIT = "C"
ON_TEMP = 35.0
OFF_TEMP = 30.0

# All timings in seconds. Threshold and minimum-state timers run concurrently.
POLL_SECONDS = 1
HOT_SECONDS = 30
COOL_SECONDS = 60
MIN_ON_SECONDS = 120
MIN_OFF_SECONDS = 60
RETRY_SECONDS = 10
COMMAND_TIMEOUT = 20

PORT = "/dev/i2c-2"
ADDRESS = 0x44
I2C_SLAVE = 0x0703

RELAY_PORT = 2661
PROTOCOL = "WDR-MGMT/1"
RELAY_HOST = "192.168.2.150"
RELAY_PASSWORD = 'CAV2007$!smart'
STATUS_COMMAND = "mos=5"
ON_COMMAND = "mos=5,1"
OFF_COMMAND = "mos=5,0"


def validate_settings():
    if UNIT not in ("C", "F"):
        raise ValueError("UNIT must be C or F")
    if not (math.isfinite(ON_TEMP) and math.isfinite(OFF_TEMP) and ON_TEMP > OFF_TEMP):
        raise ValueError("ON_TEMP must exceed OFF_TEMP and both must be finite")
    if min(HOT_SECONDS, COOL_SECONDS, MIN_ON_SECONDS, MIN_OFF_SECONDS) < 0:
        raise ValueError("Fan timers must be nonnegative")
    if min(POLL_SECONDS, RETRY_SECONDS, COMMAND_TIMEOUT) <= 0:
        raise ValueError("Polling, retry and timeout intervals must be positive")


def crc8(data):
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 0x80 else 0)) & 0xFF
    return crc


def get_measurements():
    import fcntl

    fd = os.open(PORT, os.O_RDWR)
    try:
        fcntl.ioctl(fd, I2C_SLAVE, ADDRESS)
        if os.write(fd, b"\x24\x00") != 2:
            raise OSError("Incomplete measurement command")
        time.sleep(0.02)
        data = os.read(fd, 6)
    finally:
        os.close(fd)

    if len(data) != 6:
        raise ValueError("Incomplete sensor response")
    if crc8(data[:2]) != data[2]:
        raise ValueError("Temperature CRC error")
    if crc8(data[3:5]) != data[5]:
        raise ValueError("Humidity CRC error")

    temperature = -45 + 175 * int.from_bytes(data[:2], "big") / 65535
    humidity = 100 * int.from_bytes(data[3:5], "big") / 65535
    return temperature, humidity


# Web Relay management protocol from webrelayctl.py.
def receive_line(connection: socket.socket) -> str:
    data = bytearray()
    while len(data) < 4096:
        chunk = connection.recv(1)
        if not chunk:
            break
        if chunk == b"\n":
            break
        if chunk != b"\r":
            data.extend(chunk)
    if not data:
        raise RuntimeError("The Web Relay closed the connection without a response")
    return data.decode("utf-8", errors="replace")


def send_command(password, command):
    if any(character in command for character in "\r\n\0"):
        raise RuntimeError("The Web Relay accepts one command per connection")
    with socket.create_connection((RELAY_HOST, RELAY_PORT), timeout=COMMAND_TIMEOUT) as connection:
        greeting = receive_line(connection)
        fields = greeting.split()
        if len(fields) != 3 or fields[0] != PROTOCOL:
            raise RuntimeError(f"Unexpected Web Relay greeting: {greeting}")

        serial_number, nonce = fields[1], fields[2]
        signed_text = f"{PROTOCOL}|{serial_number}|{nonce}".encode("ascii")
        digest = hmac.new(password.encode("utf-8"), signed_text, hashlib.sha256).hexdigest()
        connection.sendall(f"AUTH {digest}\n".encode("ascii"))

        authentication = receive_line(connection)
        if authentication != "OK authenticated":
            raise RuntimeError(authentication)

        connection.sendall(f"{command}\n".encode("utf-8"))
        response = receive_line(connection)
        if not response.startswith("OK "):
            raise RuntimeError(response)
        return response


class Fan:
    def __init__(self, password):
        self.password = password
        self.state = "UNKNOWN"
        self.changed = None
        self.pending = None
        self.since = None
        self.retry_after = 0

    def sync_state(self, now):
        """Read the output before controlling it, including after an uncertain write."""
        if self.state != "UNKNOWN" or now < self.retry_after:
            return ""
        try:
            response = send_command(self.password, STATUS_COMMAND)
            fields = response.lower().partition(" name=")[0].split()
            states = [field[6:] for field in fields if field.startswith("state=")]
            if states not in (["on"], ["off"]):
                raise RuntimeError("Invalid relay state")
        except (OSError, RuntimeError, UnicodeError) as error:
            self.retry_after = time.monotonic() + RETRY_SECONDS
            return f"Status failed: {error}"
        self.state = states[0].upper()
        # The relay does not report how long it has been in this state.
        self.changed = time.monotonic()
        return f"Read {self.state}"

    def evaluate(self, temp_c, now):
        """Return a requested state only when both timers have elapsed."""
        target = None
        if temp_c is not None and self.state != "UNKNOWN":
            temp = temp_c if UNIT == "C" else temp_c * 9 / 5 + 32
            if temp >= ON_TEMP:
                target = "ON"
            elif temp <= OFF_TEMP:
                target = "OFF"
        if target is None or target == self.state:
            self.pending = None
            return None
        if self.pending != target:
            self.pending, self.since = target, now
        delay = HOT_SECONDS if target == "ON" else COOL_SECONDS
        minimum = MIN_OFF_SECONDS if target == "ON" else MIN_ON_SECONDS
        ready = max(self.since + delay, self.retry_after)
        if self.changed is not None:
            ready = max(ready, self.changed + minimum)
        self.remaining = math.ceil(max(0, ready - now))
        return target if now >= ready else None

    def apply(self, target):
        payload = ON_COMMAND if target == "ON" else OFF_COMMAND
        try:
            send_command(self.password, payload)
        except (OSError, RuntimeError, UnicodeError) as error:
            self.state = "UNKNOWN"
            self.pending = None
            self.retry_after = time.monotonic() + RETRY_SECONDS
            return f"{target} failed: {error}"
        self.state = target
        self.changed = time.monotonic()
        self.pending = None
        return f"Set {target}"


def main():
    validate_settings()
    password = os.environ.get("WDR_MGMT_PASSWORD") or RELAY_PASSWORD
    if not password:
        sys.exit("Set RELAY_PASSWORD or WDR_MGMT_PASSWORD.")

    fan = Fan(password)
    print(f"Relay {RELAY_HOST} | ON >= {ON_TEMP:g} {UNIT} for {HOT_SECONDS}s | "
          f"OFF <= {OFF_TEMP:g} {UNIT} for {COOL_SECONDS}s | "
          f"Minimum ON {MIN_ON_SECONDS}s / OFF {MIN_OFF_SECONDS}s", flush=True)
    terminal = sys.stdout.isatty()
    while True:
        start = time.monotonic()
        event = fan.sync_state(start)
        try:
            temp, _ = get_measurements()
            reading = f"{temp:.2f} C / {temp * 9 / 5 + 32:.2f} F"
        except (OSError, ValueError) as error:
            temp = None
            reading = f"Sensor error: {error}"

        target = fan.evaluate(temp, time.monotonic())
        if target:
            event = fan.apply(target)
        if not event and fan.pending:
            event = f"{fan.pending} in {fan.remaining}s"
        line = f"{time.strftime('%H:%M:%S')} | {reading} | Fan {fan.state} | {event}"
        if terminal:
            print("\r\033[2K" + line, end="\n" if target else "", flush=True)
        else:
            print(line, flush=True)
        time.sleep(max(0, POLL_SECONDS - (time.monotonic() - start)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. No shutdown command sent.")
