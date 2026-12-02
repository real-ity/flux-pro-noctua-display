import contextlib
from decimal import Decimal
import io
import subprocess
import unittest
from unittest.mock import patch

import flux_display as flux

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
            self.assertEqual(flux.main(["--gpu-pci", "0000:01:00.0"]), 0)
        send.assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), [
            "Dry run | CPU Tctl 42.5 °C | GPU 63.2 °C",
            f"Packet (64 bytes): {EXAMPLE.hex(' ')}",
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
