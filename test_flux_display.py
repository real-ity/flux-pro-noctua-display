import contextlib
from decimal import Decimal
import io
import signal
import subprocess
import unittest
from unittest.mock import call, patch

import flux_display as flux

PCI = "0000:01:00.0"
WATCH_ARGS = ["--gpu-pci", PCI, "--usb-port", "1-1", "--watch"]
EXAMPLE = bytes.fromhex("55 aa 01 01 06 04 02 05 06 03 02 1d") + bytes(52)
DESCRIPTORS = bytes.fromhex(
    "12 01 00 02 00 00 00 40 22 20 22 05 06 00 00 00 00 01"
    " 09 02 29 00 01 01 00 80 32 09 04 00 00 02 03 00 00 00"
    " 09 21 10 01 00 01 22 22 00 07 05 03 03 40 00 01"
    " 07 05 81 03 40 00 01"
)


class DisplayTests(unittest.TestCase):
    def test_dry_run_prints_exact_example_without_opening_usb(self):
        output = io.StringIO()
        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", return_value=Decimal("63.2")),
              patch.object(flux, "send_once") as send,
              contextlib.redirect_stdout(output)):
            self.assertEqual(flux.main(["--gpu-pci", PCI, "--usb-port", "1-1"]), 0)
        send.assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), [
            "Dry run | CPU Tctl 42.5 °C | GPU 63.2 °C",
            f"Packet (64 bytes): {EXAMPLE.hex(' ')}",
        ])

    def test_cli_rejects_invalid_write_modes_before_reading_hardware(self):
        for flags, message in (
            (["--watch"], "--watch requires --usb-port"),
            (["--send-once"], "--send-once requires --usb-port"),
            (["--watch", "--send-once", "--usb-port", "1-1"], "not allowed"),
            (["--watch", "--usb-port", "../1-1"], "must be a USB sysfs device basename"),
        ):
            with (self.subTest(flags=flags),
                  patch.object(flux, "read_cpu") as cpu,
                  patch.object(flux, "read_gpu") as gpu,
                  patch.object(flux, "send_once") as send,
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                with self.assertRaises(SystemExit) as raised:
                    flux.main(["--gpu-pci", PCI, *flags])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(message, errors.getvalue())
                cpu.assert_not_called()
                gpu.assert_not_called()
                send.assert_not_called()

    def test_send_once_transmits_exact_example(self):
        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", return_value=Decimal("63.2")),
              patch.object(flux, "send_once") as send,
              contextlib.redirect_stdout(io.StringIO()) as output):
            self.assertEqual(flux.main([*WATCH_ARGS[:-1], "--send-once"]), 0)
        send.assert_called_once_with("1-1", EXAMPLE)
        self.assertTrue(output.getvalue().endswith("Sent 64 bytes and released interface 0.\n"))

    def test_watch_sends_independent_markers_and_recovers(self):
        cpu_only_missing = bytes.fromhex("55 aa 01 01 06 ee ee ee 06 03 02 dc") + bytes(52)
        gpu_only_missing = bytes.fromhex("55 aa 01 01 06 04 02 05 ee ee ee dc") + bytes(52)
        both_missing = bytes.fromhex("55 aa 01 01 06 ee ee ee ee ee ee 9b") + bytes(52)
        cpu = Decimal("42.5")
        gpu = Decimal("63.2")
        previous_handler = signal.getsignal(signal.SIGTERM)

        def transmit(_port, _packet):
            if send.call_count == 5:
                handler = signal.getsignal(signal.SIGTERM)
                self.assertIsNot(handler, previous_handler)
                signal.raise_signal(signal.SIGTERM)

        with (patch.object(flux, "read_cpu", side_effect=[
                  cpu, OSError("unreadable"), Decimal("NaN"), cpu, cpu]),
              patch.object(flux, "read_gpu", side_effect=[
                  gpu, gpu, subprocess.TimeoutExpired("nvidia-smi", 5), Decimal("100"), gpu]),
              patch.object(flux, "send_once", side_effect=transmit) as send,
              patch.object(flux.time, "sleep"),
              contextlib.redirect_stdout(io.StringIO()) as output,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(flux.main(WATCH_ARGS), 0)

        self.assertIs(signal.getsignal(signal.SIGTERM), previous_handler)
        self.assertEqual(send.call_args_list, [
            call("1-1", packet) for packet in
            (EXAMPLE, cpu_only_missing, both_missing, gpu_only_missing, EXAMPLE)
        ])
        self.assertEqual(output.getvalue().splitlines(), ["First display update sent"])
        self.assertEqual(errors.getvalue().splitlines(), [
            "CPU Tctl unavailable: unreadable",
            "GPU unavailable: Command 'nvidia-smi' timed out after 5 seconds",
            "CPU Tctl recovered",
            "GPU recovered",
        ])

    def test_watch_usb_failure_returns_nonzero_without_retry(self):
        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", return_value=Decimal("63.2")),
              patch.object(flux, "send_once", side_effect=OSError("disconnected")) as send,
              patch.object(flux.time, "sleep") as sleep,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(flux.main(WATCH_ARGS), 1)
        send.assert_called_once_with("1-1", EXAMPLE)
        sleep.assert_not_called()
        self.assertEqual(errors.getvalue(), "USB update failed: disconnected\n")

    def test_watch_propagates_sensor_programming_errors(self):
        with (patch.object(flux, "read_cpu", side_effect=ValueError("unexpected")),
              patch.object(flux, "read_gpu") as gpu,
              patch.object(flux, "send_once") as send):
            with self.assertRaisesRegex(ValueError, "unexpected"):
                flux.main(WATCH_ARGS)
        gpu.assert_not_called()
        send.assert_not_called()

    def test_watch_interrupt_during_sensor_read_skips_usb(self):
        previous_handler = signal.getsignal(signal.SIGINT)

        def read(_pci):
            self.assertIsNot(signal.getsignal(signal.SIGINT), previous_handler)
            signal.raise_signal(signal.SIGINT)
            return Decimal("63.2")

        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", side_effect=read),
              patch.object(flux, "send_once") as send):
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

        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", return_value=Decimal("63.2")),
              patch.object(flux, "usb_snapshot", return_value=snapshot),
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

        with (patch.object(flux, "read_cpu", return_value=Decimal("42.5")),
              patch.object(flux, "read_gpu", return_value=Decimal("63.2")),
              patch.object(flux, "send_once", side_effect=transmit),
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

    def test_rejects_missing_or_ambiguous_gpu_temperature(self):
        for stdout in ("", "00000000:01:00.0, N/A", "00000000:02:00.0, 27",
                       "00000000:01:00.0, 27\n00000000:01:00.0, 28"):
            with self.subTest(stdout=stdout):
                result = subprocess.CompletedProcess([], 0, stdout)
                with patch.object(flux.subprocess, "run", return_value=result):
                    with self.assertRaises(ValueError):
                        flux.read_gpu("0000:01:00.0")


if __name__ == "__main__":
    unittest.main()
