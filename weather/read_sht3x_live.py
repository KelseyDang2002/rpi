"""Display live SHT3X readings on Linux until Ctrl+C."""

import fcntl
import os
import sys
import time

PORT = "/dev/i2c-2"
ADDRESS = 0x44
I2C_SLAVE = 0x0703
INTERVAL = 1.0  # seconds between readings


def crc8(data):
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 0x80 else 0)) & 0xFF
    return crc


def get_measurements():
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


def main():
    terminal = sys.stdout.isatty()
    try:
        while True:
            start = time.monotonic()
            try:
                temp, rh = get_measurements()
                temp_f = temp * 9 / 5 + 32
                status = (
                    f"Air Temperature: {temp:.3f} C / {temp_f:.3f} F   "
                    f"Air Humidity: {rh:.2f} %RH"
                )
            except (OSError, ValueError) as error:
                status = f"SHT3X error: {error}"

            line = f"{time.strftime('%H:%M:%S')}   {status}"
            if terminal:
                print("\r\033[2K" + line, end="", flush=True)
            else:
                print(line, flush=True)
            time.sleep(max(0, INTERVAL - (time.monotonic() - start)))
    except KeyboardInterrupt:
        if terminal:
            print()


if __name__ == "__main__":
    main()
