import contextlib
import io
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

import flux_display as flux

GPU1 = "0000:01:00.0"
GPU2 = "0000:02:00.0"
EXAMPLE = bytes.fromhex("55 aa 01 01 06 04 02 05 06 03 02 1d") + bytes(52)
INTEL_PACKET = bytes.fromhex("55 aa 01 01 06 04 02 00 06 03 02 18") + bytes(52)
NO_CPU = bytes.fromhex("55 aa 01 01 06 ee ee ee 06 03 02 dc") + bytes(52)
NO_GPU = bytes.fromhex("55 aa 01 01 06 04 02 00 ee ee ee d7") + bytes(52)
WATCH = ["--watch", "--usb-port", "1-1"]


class LinuxSensors:
    def __init__(self, root):
        self.root = root
        self.hwmon = root / "class/hwmon"
        self.pci = root / "bus/pci/devices"
        self.hwmon.mkdir(parents=True)
        self.pci.mkdir(parents=True)

    def chip(self, owner, number, name, *channels):
        chip = owner / "hwmon" / f"hwmon{number}"
        chip.mkdir(parents=True)
        (chip / "device").symlink_to(owner)
        (chip / "name").write_text(name + "\n")
        (self.hwmon / chip.name).symlink_to(chip)
        for index, (label, raw) in enumerate(channels, 1):
            (chip / f"temp{index}_label").write_text(label + "\n")
            (chip / f"temp{index}_input").write_text(raw + "\n")
        return chip

    def amd_cpu(self, number=0, pci="0000:00:18.3"):
        return self.chip(self.root / "devices/pci0000:00" / pci, number,
                         "k10temp", ("Tctl", "42500"), ("Tdie", "39000"))

    def intel_cpu(self, package=0, number=0):
        return self.chip(self.root / "devices/platform" / f"coretemp.{package}", number,
                         "coretemp", (f"Package id {package}", "42000"), ("Core 0", "35000"))

    def gpu(self, driver, pci=GPU1):
        device = self.root / "devices/pci0000:00" / pci
        device.mkdir(parents=True)
        (device / "class").write_text("0x030000\n")
        (device / "vendor").write_text("0x1002\n" if driver == "amdgpu" else "0x10de\n")
        (device / "device").write_text("0x0001\n")
        (self.pci / pci).symlink_to(device)
        binding = self.root / "bus/pci/drivers" / driver
        binding.mkdir(parents=True, exist_ok=True)
        (device / "driver").symlink_to(binding)
        return device

    def amd_gpu(self, pci=GPU1, number=1):
        return self.chip(self.gpu("amdgpu", pci), number, "amdgpu",
                         ("edge", "63200"), ("junction", "87000"), ("mem", "71000"))

    def renumber(self, chip, number):
        (self.hwmon / chip.name).unlink()
        renamed = chip.rename(chip.with_name(f"hwmon{number}"))
        (self.hwmon / renamed.name).symlink_to(renamed)
        return renamed


class SensorTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        temporary = stack.enter_context(tempfile.TemporaryDirectory())
        self.tree = LinuxSensors(Path(temporary))
        stack.enter_context(patch.object(flux, "SYSFS", self.tree.root))
        self.run_smi = stack.enter_context(patch("subprocess.run", side_effect=FileNotFoundError("nvidia-smi")))
        self.send = stack.enter_context(patch.object(flux, "send_once"))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.errors = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def assert_packet(self, packet):
        self.assertIn(f"Packet (64 bytes): {packet.hex(' ')}", self.output.getvalue())

    def test_intel_package_and_amd_edge_dry_run(self):
        self.tree.intel_cpu()
        self.tree.amd_gpu()
        self.assertEqual(flux.main([]), 0)
        self.assert_packet(INTEL_PACKET)
        self.run_smi.assert_not_called()
        self.send.assert_not_called()

    def smi_output(self, stdout="00000000:01:00.0, 63.2\n"):
        self.run_smi.side_effect = None
        self.run_smi.return_value = subprocess.CompletedProcess([], 0, stdout)

    def assert_cli_error(self, args, message):
        self.errors.seek(0)
        self.errors.truncate()
        with self.assertRaises(SystemExit) as raised:
            flux.main(args)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn(message, self.errors.getvalue())

    def watch_packets(self, *after_send, args=()):
        actions = iter(after_send)
        previous = signal.getsignal(signal.SIGTERM)

        def transmit(_port, _packet):
            action = next(actions, None)
            if action is None:
                self.assertIsNot(signal.getsignal(signal.SIGTERM), previous)
                signal.raise_signal(signal.SIGTERM)
            else:
                action()

        self.send.side_effect = transmit
        with patch.object(flux.time, "sleep"):
            self.assertEqual(flux.main([*WATCH, *args]), 0)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        return self.send.call_args_list

    def test_amd_nvidia_legacy_dry_run_and_send_once(self):
        self.tree.amd_cpu()
        self.tree.gpu("nvidia")
        self.smi_output()
        legacy = ["--gpu-pci", "00000000:01:00.0", "--usb-port", "1-1"]
        self.assertEqual(flux.main(legacy), 0)
        self.assertIn("Dry run | CPU Tctl 42.500 °C | GPU 63.2 °C", self.output.getvalue())
        self.assert_packet(EXAMPLE)
        self.send.assert_not_called()
        self.run_smi.assert_called_once_with(
            ["nvidia-smi", "--id=0000:01:00.0", "--query-gpu=pci.bus_id,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=True, timeout=5,
        )
        self.assertEqual(flux.main([*legacy, "--send-once"]), 0)
        self.send.assert_called_once_with("1-1", EXAMPLE)
        self.assertTrue(self.output.getvalue().endswith("Sent 64 bytes and released interface 0.\n"))

    def test_intel_nvidia_auto_selection(self):
        self.tree.intel_cpu()
        self.tree.gpu("nvidia")
        self.smi_output()
        self.assertEqual(flux.main([]), 0)
        self.assert_packet(INTEL_PACKET)
        self.send.assert_not_called()

    def test_amd_cpu_and_gpu_send_once(self):
        self.tree.amd_cpu()
        self.tree.amd_gpu()
        self.assertEqual(flux.main(["--send-once", "--usb-port", "1-1"]), 0)
        self.send.assert_called_once_with("1-1", EXAMPLE)
        self.run_smi.assert_not_called()

    def test_two_gpus_require_pci_choice_and_list_stable_choices(self):
        self.tree.intel_cpu()
        gpu = self.tree.amd_gpu(GPU2, number=24)
        self.tree.gpu("nvidia")
        self.assert_cli_error([], "ambiguous GPU sources")
        self.assertIn("--gpu-pci", self.errors.getvalue())
        self.assertEqual(flux.main(["--list-sensors"]), 0)
        first = self.output.getvalue()
        self.assertEqual(first.splitlines(), [
            "CPU --cpu-package 0 (coretemp:Package id 0)",
            f"GPU --gpu-pci {GPU1} (nvidia:temperature.gpu)",
            f"GPU --gpu-pci {GPU2} (amdgpu:edge)",
        ])
        self.tree.renumber(gpu, 7)
        self.output.seek(0)
        self.output.truncate()
        self.assertEqual(flux.main(["--list-sensors"]), 0)
        self.assertEqual(self.output.getvalue(), first)
        self.assertEqual(flux.main(["--gpu-pci", "00000000:02:00.0"]), 0)
        self.assert_packet(INTEL_PACKET)
        self.run_smi.assert_not_called()
        self.send.assert_not_called()

    def test_multiple_cpu_packages_require_explicit_choice(self):
        self.tree.intel_cpu(1, number=8)
        self.tree.intel_cpu(2, number=3)
        self.tree.amd_gpu()
        self.assert_cli_error([], "ambiguous CPU sources (1, 2); use --cpu-package")
        self.assertEqual(flux.main(["--cpu-package", "2"]), 0)
        self.assert_packet(INTEL_PACKET)
        self.assert_cli_error(["--cpu-package", "0"], "no supported CPU source")
        self.send.assert_not_called()

    def test_select_amd_cpu_socket_by_its_pci_address(self):
        self.tree.amd_cpu(number=0, pci="0000:00:18.3")
        self.tree.amd_cpu(number=4, pci="0000:00:19.3")
        self.tree.amd_gpu()
        self.assert_cli_error([], "ambiguous CPU sources")
        self.assertEqual(flux.main(["--cpu-package", "0000:00:19.3"]), 0)
        self.assert_packet(EXAMPLE)

    def test_unsupported_and_absent_sensors(self):
        self.tree.gpu("i915")
        self.tree.gpu("nouveau", GPU2)
        self.tree.chip(self.tree.root / "devices/platform/coretemp.0", 0, "coretemp", ("Core 0", "35000"))
        self.tree.chip(self.tree.root / "devices/platform/other", 2, "other", ("Tctl", "42500"))
        self.assertEqual(flux.main(["--list-sensors"]), 0)
        self.assertEqual(self.output.getvalue().splitlines(), [
            "CPU: no supported sources", "GPU: no supported sources",
        ])
        self.assert_cli_error([], "no supported CPU source")
        self.tree.amd_cpu(number=3)
        self.assert_cli_error([], "no supported GPU source")
        self.assert_cli_error(["--gpu-pci", GPU1], f"no supported GPU at {GPU1}")
        self.assert_cli_error(["--gpu-pci", "0"], "invalid PCI address")
        self.run_smi.assert_not_called()
        self.send.assert_not_called()

    def test_amd_gpu_rejects_missing_or_duplicate_edge_and_foreign_hwmon(self):
        self.tree.intel_cpu()
        chip = self.tree.amd_gpu()
        foreign = self.tree.amd_gpu(GPU2, number=3)
        (chip / "temp1_label").unlink()
        (chip.parent / "hwmon8").symlink_to(foreign)
        self.assertEqual(flux.main([]), 0)
        self.assert_packet(INTEL_PACKET)
        self.assertEqual(flux.main(["--list-sensors"]), 0)
        self.assertIn(f"GPU --gpu-pci {GPU1} (amdgpu:edge) [requires one edge channel]", self.output.getvalue())
        self.assert_cli_error(["--gpu-pci", GPU1], "amdgpu:edge channel, found 0")
        (chip / "temp1_label").write_text("edge\n")
        (chip / "temp2_label").write_text("edge\n")
        self.assert_cli_error(["--gpu-pci", GPU1], "amdgpu:edge channel, found 2")
        self.run_smi.assert_not_called()
        self.send.assert_not_called()

    def test_amd_gpu_rejects_pci_alias(self):
        self.tree.intel_cpu()
        chip = self.tree.amd_gpu(GPU2)
        (self.tree.pci / GPU1).symlink_to(chip.parent.parent)
        self.assert_cli_error(["--gpu-pci", GPU1], f"no supported GPU at {GPU1}")
        self.send.assert_not_called()

    def test_nvidia_subprocess_failures_and_wrong_identity(self):
        self.tree.amd_cpu()
        self.tree.gpu("nvidia")
        for exception in (FileNotFoundError("nvidia-smi"),
                          subprocess.CalledProcessError(1, "nvidia-smi"),
                          subprocess.TimeoutExpired("nvidia-smi", 5)):
            with self.subTest(exception=exception):
                self.run_smi.side_effect = exception
                self.assert_cli_error(["--send-once", "--usb-port", "1-1"], str(exception))
        for stdout, message in (
            ("", "found 0 rows"),
            ("00000000:01:00.0, N/A", "temperature is unavailable"),
            ("00000000:02:00.0, 63.2", "did not return the selected GPU"),
            ("0, 63.2", "invalid PCI address"),
            ("00000000:01:00.0, 63.2\n00000000:01:00.0, 63.2", "found 2 rows"),
        ):
            with self.subTest(stdout=stdout):
                self.smi_output(stdout)
                self.assert_cli_error(["--gpu-pci", GPU1], message)
        self.send.assert_not_called()

    def test_watch_recovers_same_gpu_and_cpu_without_falling_back(self):
        cpu = self.tree.intel_cpu()
        gpu = self.tree.amd_gpu()
        device = gpu.parent.parent

        def lose_cpu():
            (cpu / "temp1_input").write_text("broken")
            self.tree.intel_cpu(1, number=4)

        def recover_cpu_and_lose_gpu():
            new_cpu = self.tree.renumber(cpu, 10)
            other = self.tree.intel_cpu(2, number=0)
            (other / "temp1_input").write_text("77000")
            (new_cpu / "temp1_input").write_text("42000")
            (self.tree.pci / GPU1).unlink()
            self.tree.amd_gpu(GPU2, number=8)

        def replace_at_same_address():
            (device / "device").write_text("0x0002")
            (self.tree.pci / GPU1).symlink_to(device)

        def recover_gpu():
            (device / "device").write_text("0x0001")
            self.tree.renumber(gpu, 12)

        packets = self.watch_packets(lose_cpu, recover_cpu_and_lose_gpu, replace_at_same_address, recover_gpu)
        self.assertEqual(packets, [call("1-1", p) for p in (INTEL_PACKET, NO_CPU, NO_GPU, NO_GPU, INTEL_PACKET)])
        self.assertEqual(self.errors.getvalue().count(" unavailable:"), 2)
        self.assertIn("CPU Package id 0 recovered", self.errors.getvalue())
        self.assertIn("GPU recovered", self.errors.getvalue())
        self.run_smi.assert_not_called()

    def test_watch_does_not_adopt_a_reenumerated_gpu_at_the_same_address(self):
        self.tree.intel_cpu()
        gpu = self.tree.amd_gpu()
        device = gpu.parent.parent

        def reenumerate():
            (self.tree.pci / GPU1).unlink()
            (self.tree.hwmon / gpu.name).unlink()
            device.rename(device.with_name("old-device"))
            self.tree.amd_gpu()

        self.assertEqual(self.watch_packets(reenumerate), [
            call("1-1", INTEL_PACKET), call("1-1", NO_GPU),
        ])

    def test_watch_does_not_adopt_replacement_for_initially_unbound_gpu(self):
        self.tree.intel_cpu()
        gpu = self.tree.amd_gpu()
        device = gpu.parent.parent
        (device / "driver").unlink()

        def replace():
            (self.tree.pci / GPU1).unlink()
            (self.tree.hwmon / gpu.name).unlink()
            device.rename(device.with_name("old-device"))
            self.tree.amd_gpu()

        self.assertEqual(self.watch_packets(replace, args=["--gpu-pci", GPU1]), [
            call("1-1", NO_GPU), call("1-1", NO_GPU),
        ])

    def test_watch_recovers_when_same_pci_device_binds(self):
        self.tree.intel_cpu()
        gpu = self.tree.amd_gpu()
        binding = gpu.parent.parent / "driver"
        driver = binding.resolve()
        binding.unlink()
        self.assertEqual(self.watch_packets(lambda: binding.symlink_to(driver),
                                            args=["--gpu-pci", GPU1]), [
            call("1-1", NO_GPU), call("1-1", INTEL_PACKET),
        ])

    def test_watch_marks_nvidia_failures_and_retries_same_pci(self):
        self.tree.amd_cpu()
        self.tree.gpu("nvidia")
        self.tree.gpu("nvidia", GPU2)
        missing = bytes.fromhex("55 aa 01 01 06 04 02 05 ee ee ee dc") + bytes(52)

        def wrong_pci():
            self.smi_output("00000000:02:00.0, 63.2")

        def timeout():
            self.run_smi.side_effect = subprocess.TimeoutExpired("nvidia-smi", 5)

        packets = self.watch_packets(wrong_pci, timeout, self.smi_output, args=["--gpu-pci", GPU1])
        self.assertEqual(packets, [call("1-1", p) for p in (missing, missing, missing, EXAMPLE)])
        for invocation in self.run_smi.call_args_list:
            self.assertIn("--id=" + GPU1, invocation.args[0])
        self.assertIn("GPU recovered", self.errors.getvalue())

    def test_watch_recovers_an_explicit_gpu_absent_at_startup(self):
        self.tree.intel_cpu()
        self.tree.amd_gpu(GPU2, number=2)
        self.assertEqual(self.watch_packets(self.tree.amd_gpu, args=["--gpu-pci", GPU1]), [
            call("1-1", NO_GPU), call("1-1", INTEL_PACKET),
        ])
        self.run_smi.assert_not_called()

    def test_watch_marks_out_of_range_cpu_and_missing_gpu_independently(self):
        cpu = self.tree.amd_cpu()
        gpu = self.tree.amd_gpu()
        (cpu / "temp1_input").write_text("100000")
        (gpu / "temp1_input").unlink()
        missing = bytes.fromhex("55 aa 01 01 06 ee ee ee ee ee ee 9b") + bytes(52)

        def recover_gpu():
            (gpu / "temp1_input").write_text("63200")

        self.assertEqual(self.watch_packets(recover_gpu), [call("1-1", missing), call("1-1", NO_CPU)])

    def test_watch_absent_auto_cpu_stays_unselected(self):
        self.tree.amd_gpu()
        packets = self.watch_packets(self.tree.amd_cpu)
        self.assertEqual(packets, [call("1-1", NO_CPU)] * 2)
        self.assertIn("no supported CPU source", self.errors.getvalue())


if __name__ == "__main__":
    unittest.main()
