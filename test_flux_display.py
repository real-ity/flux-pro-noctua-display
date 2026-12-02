import contextlib
from decimal import Decimal
import io
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import flux_display as flux
from test_sensor_discovery import EXAMPLE, GPU1 as PCI, LinuxSensors

WATCH_ARGS = ["--gpu-pci", PCI, "--usb-port", "1-1", "--watch"]
DESCRIPTORS = bytes.fromhex(
    "12 01 00 02 00 00 00 40 22 20 22 05 06 00 00 00 00 01"
    " 09 02 29 00 01 01 00 80 32 09 04 00 00 02 03 00 00 00"
    " 09 21 10 01 00 01 22 22 00 07 05 03 03 40 00 01"
    " 07 05 81 03 40 00 01"
)


class DisplayTests(unittest.TestCase):
    def watch_fixture(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        tree = LinuxSensors(Path(stack.enter_context(tempfile.TemporaryDirectory())))
        tree.amd_cpu()
        tree.gpu("nvidia")
        stack.enter_context(patch.object(flux, "SYSFS", tree.root))
        return stack.enter_context(patch("subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, "00000000:01:00.0, 63.2",
        )))

    def test_cli_rejects_invalid_write_modes_before_reading_hardware(self):
        for flags, message in (
            (["--watch"], "--watch requires --usb-port"),
            (["--send-once"], "--send-once requires --usb-port"),
            (["--watch", "--send-once", "--usb-port", "1-1"], "not allowed"),
            (["--watch", "--usb-port", "../1-1"], "must be a USB sysfs device basename"),
        ):
            with (self.subTest(flags=flags),
                  patch.object(flux, "Sensors") as sensors,
                  patch.object(flux, "send_once") as send,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                with self.assertRaises(SystemExit) as raised:
                    flux.main(["--gpu-pci", PCI, *flags])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(message, errors.getvalue())
                sensors.assert_not_called()
                send.assert_not_called()

    def test_watch_usb_failure_returns_nonzero_without_retry(self):
        self.watch_fixture()
        with (patch.object(flux, "send_once", side_effect=OSError("disconnected")) as send,
              patch.object(flux.time, "sleep") as sleep,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(flux.main(WATCH_ARGS), 1)
        send.assert_called_once_with("1-1", EXAMPLE)
        sleep.assert_not_called()
        self.assertEqual(errors.getvalue(), "USB update failed: disconnected\n")

    def test_watch_propagates_unexpected_errors(self):
        self.watch_fixture().side_effect = ValueError("unexpected")
        with patch.object(flux, "send_once") as send:
            with self.assertRaisesRegex(ValueError, "unexpected"):
                flux.main(WATCH_ARGS)
        send.assert_not_called()

    def test_watch_interrupt_during_sensor_read_skips_usb(self):
        previous_handler = signal.getsignal(signal.SIGINT)

        def read(*_args, **_kwargs):
            self.assertIsNot(signal.getsignal(signal.SIGINT), previous_handler)
            signal.raise_signal(signal.SIGINT)
            return subprocess.CompletedProcess([], 0, "00000000:01:00.0, 63.2")

        self.watch_fixture().side_effect = read
        with patch.object(flux, "send_once") as send:
            self.assertEqual(flux.main(WATCH_ARGS), 0)
        send.assert_not_called()
        self.assertIs(signal.getsignal(signal.SIGINT), previous_handler)

    def test_watch_terminates_after_releasing_claimed_interface(self):
        previous_handler = signal.getsignal(signal.SIGTERM)
        snapshot = (1, 2, 123, 1, DESCRIPTORS)

        def transfer(_lib, _handle, packet):
            self.assertEqual(packet, EXAMPLE)
            lib.libusb_claim_interface.assert_called_once()
            self.assertIsNot(signal.getsignal(signal.SIGTERM), previous_handler)
            signal.raise_signal(signal.SIGTERM)

        self.watch_fixture()
        with (patch.object(flux, "usb_snapshot", return_value=snapshot),
              patch.object(flux.os, "open", return_value=7),
              patch.object(flux.os, "fstat") as fstat,
              patch.object(flux.os, "pread", return_value=DESCRIPTORS),
              patch.object(flux.os, "close") as close,
              patch.object(flux, "load_libusb") as load,
              patch.object(flux, "transfer_report", side_effect=transfer) as send,
              patch.object(flux.time, "sleep") as sleep,
              contextlib.redirect_stdout(io.StringIO())):
            fstat.return_value.st_mode = flux.stat.S_IFCHR
            fstat.return_value.st_rdev = 123
            lib = load.return_value
            lib.libusb_set_option.return_value = 0
            lib.libusb_init.return_value = 0
            lib.libusb_wrap_sys_device.return_value = 0
            lib.libusb_kernel_driver_active.return_value = 0
            lib.libusb_claim_interface.return_value = 0
            lib.libusb_release_interface.return_value = 0
            self.assertEqual(flux.main(WATCH_ARGS), 0)
        send.assert_called_once()
        self.assertEqual([item[0] for item in lib.mock_calls[-3:]],
                         ["libusb_release_interface", "libusb_close", "libusb_exit"])
        close.assert_called_once_with(7)
        sleep.assert_not_called()
        self.assertIs(signal.getsignal(signal.SIGTERM), previous_handler)

    def test_watch_resumes_cadence_after_slow_update_and_logs_health(self):
        now = 0.0
        update_starts = []
        previous_handler = signal.getsignal(signal.SIGTERM)

        def sleep(delay):
            nonlocal now
            now += delay

        def transmit(_port, _packet):
            nonlocal now
            update_starts.append(now)
            if len(update_starts) == 2:
                now += 62.0
            if len(update_starts) == 4:
                self.assertIsNot(signal.getsignal(signal.SIGTERM), previous_handler)
                signal.raise_signal(signal.SIGTERM)

        self.watch_fixture()
        with (patch.object(flux, "send_once", side_effect=transmit),
              patch.object(flux.time, "monotonic", side_effect=lambda: now),
              patch.object(flux.time, "sleep", side_effect=sleep),
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(flux.main(WATCH_ARGS), 0)
        self.assertEqual(update_starts, [0.0, 1.0, 64.0, 65.0])
        self.assertEqual(output.getvalue().splitlines(), [
            "First display update sent", "Display updates active",
        ])

    def test_temperature_limits_and_truncation(self):
        for value, digits in (
            ("0", "00 00 00"), ("42.599", "04 02 05"), ("99.9", "09 09 09"),
            ("99.901", "ee ee ee"), ("-0.001", "ee ee ee"),
        ):
            with self.subTest(value=value):
                self.assertEqual(flux.temperature_digits(Decimal(value)), bytes.fromhex(digits))

    def test_exact_cached_descriptor_is_accepted(self):
        with patch.object(flux.os, "pread", return_value=DESCRIPTORS) as pread:
            flux.verify_open_descriptor(7, DESCRIPTORS, 1)
        pread.assert_called_once_with(7, len(DESCRIPTORS) + 1, 0)

    def test_rejects_matching_sysfs_and_fd_with_wrong_layout(self):
        for offset in (10, 12, 31, 36, 47, 49):
            with self.subTest(offset=offset):
                altered = bytearray(DESCRIPTORS)
                altered[offset] ^= 1
                with patch.object(flux.os, "pread", return_value=bytes(altered)):
                    with self.assertRaisesRegex(ValueError, "layout does not match|unexpected USB endpoint count"):
                        flux.verify_open_descriptor(7, bytes(altered), 1)

    def test_open_fd_mismatch_stops_before_libusb(self):
        snapshot = (1, 2, 123, 1, DESCRIPTORS)
        with (patch.object(flux, "usb_snapshot", return_value=snapshot),
              patch.object(flux.os, "open", return_value=7),
              patch.object(flux.os, "fstat") as fstat,
              patch.object(flux.os, "pread", return_value=DESCRIPTORS[:-1]),
              patch.object(flux.os, "close") as close,
              patch.object(flux, "load_libusb") as load):
            fstat.return_value.st_mode = flux.stat.S_IFCHR
            fstat.return_value.st_rdev = 123
            with self.assertRaisesRegex(ValueError, "differ from the selected sysfs device"):
                flux.send_once("1-1", EXAMPLE)
        load.assert_not_called()
        close.assert_called_once_with(7)

if __name__ == "__main__":
    unittest.main()
