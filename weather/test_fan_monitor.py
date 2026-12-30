import unittest
from unittest.mock import Mock, patch

from fan_monitor import Fan, get_measurements, send_command


class FanTests(unittest.TestCase):
    @patch.dict("sys.modules", fcntl=Mock())
    @patch("fan_monitor.time.sleep")
    @patch("fan_monitor.os")
    def test_sensor(self, device, sleep):
        device.write.return_value = 2
        device.read.side_effect = [bytes.fromhex("beef92beef92"), bytes(6)]
        temp, rh = get_measurements()
        self.assertAlmostEqual(temp, 85.523, places=3)
        self.assertAlmostEqual(rh, 74.58, places=2)
        with self.assertRaisesRegex(ValueError, "CRC"):
            get_measurements()
        self.assertEqual(device.close.call_count, 2)

    @patch("fan_monitor.socket.create_connection")
    def test_relay(self, connect):
        conn = connect.return_value.__enter__.return_value
        for reply in [b"OK relay on", b"ERR rejected"]:
            stream = b"WDR-MGMT/1 serial nonce\r\nOK authenticated\n" + reply + b"\n"
            conn.recv.side_effect = [bytes([b]) for b in stream]
            if reply.startswith(b"OK"):
                self.assertEqual(send_command("test", "mos=5,1"), "OK relay on")
                conn.sendall.assert_called_with(b"mos=5,1\n")
            else:
                with self.assertRaisesRegex(RuntimeError, "rejected"):
                    send_command("test", "mos=5,0")

    def test_spike_and_sensor_failure_restart_timer(self):
        fan = Fan("test")
        fan.state = "OFF"
        for second, temp in [(0, 35), (29, 34), (30, 36), (59, None), (60, 35), (89, 35)]:
            self.assertIsNone(fan.evaluate(temp, second))
        self.assertEqual(fan.evaluate(35, 90), "ON")

    @patch.multiple("fan_monitor", UNIT="F", ON_TEMP=95, OFF_TEMP=86)
    @patch("fan_monitor.send_command")
    @patch("fan_monitor.time.monotonic", side_effect=[30, 150, 210])
    def test_minimum_times_and_no_repeated_commands(self, clock, run):
        fan = Fan("test")
        fan.state = "OFF"
        for second, temp, expected in [
            (0, 35, None), (30, 35, "ON"), (31, 35, None),
            (32, 30, None), (92, 30, None), (149, 30, None),
            (150, 30, "OFF"), (151, 35, None), (181, 35, None),
            (210, 35, "ON"), (211, 32, None), (212, 36, None),
        ]:
            target = fan.evaluate(temp, second)
            self.assertEqual(target, expected)
            if target:
                fan.apply(target)
        self.assertEqual([call[0][1] for call in run.call_args_list],
                         ["mos=5,1", "mos=5,0", "mos=5,1"])

    @patch("fan_monitor.time.monotonic", return_value=0)
    @patch("fan_monitor.send_command")
    def test_startup_status(self, run, clock):
        for state, temp, minimum in [("on", 29, 120), ("off", 36, 60)]:
            fan = Fan("test")
            run.reset_mock()
            run.return_value = f"OK relay=5 state={state} critical=0 scheduled=0 name=Fan"
            fan.sync_state(0)
            self.assertEqual(fan.state, state.upper())
            fan.sync_state(1)
            run.assert_called_once_with("test", "mos=5")
            self.assertIsNone(fan.evaluate(temp, 0))
            self.assertIsNone(fan.evaluate(temp, minimum - 1))
            self.assertEqual(fan.evaluate(temp, minimum), "OFF" if state == "on" else "ON")

    @patch("fan_monitor.time.monotonic", return_value=0)
    @patch("fan_monitor.send_command", side_effect=["OK state=invalid", "OK state=on"])
    def test_unknown_blocks_writes_and_retries_status(self, run, clock):
        fan = Fan("test")
        fan.sync_state(0)
        fan.sync_state(9)
        self.assertEqual(run.call_count, 1)
        self.assertIsNone(fan.evaluate(40, 0))
        self.assertIsNone(fan.evaluate(40, 30))
        fan.sync_state(30)
        self.assertEqual(fan.state, "ON")

    @patch("fan_monitor.time.monotonic", return_value=60)
    @patch("fan_monitor.send_command", side_effect=[OSError("failed"), "OK state=off"])
    def test_failed_command_retries(self, run, clock):
        fan = Fan("test")
        fan.state = "ON"
        self.assertIsNone(fan.evaluate(30, 0))
        fan.apply(fan.evaluate(30, 60))
        self.assertEqual(fan.state, "UNKNOWN")
        self.assertIsNone(fan.evaluate(30, 69))
        fan.sync_state(70)
        self.assertEqual(fan.state, "OFF")
        self.assertIsNone(fan.evaluate(30, 71))
        self.assertEqual([call[0][1] for call in run.call_args_list], ["mos=5,0", "mos=5"])


if __name__ == "__main__":
    unittest.main()
