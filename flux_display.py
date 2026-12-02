#!/usr/bin/env python3
"""Build or send Antec Flux Pro temperature reports."""

import argparse
import ctypes as C
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

SYSFS = Path("/sys")
USB = Path("/sys/bus/usb/devices")
USB_NODES = Path("/dev/bus/usb")
REPORT_SIZE = 64
USB_TIMEOUT_MS = 1000
WATCH_INTERVAL = 1.0
HEALTH_INTERVAL = 60.0
MISSING_TEMPERATURE = b"\xee" * 3
IDENTITY = bytes.fromhex("22 20 22 05 06 00")  # VID, PID, bcdDevice
HID_AND_OUT = bytes.fromhex("09 21 10 01 00 01 22 22 00 07 05 03 03 40 00 01")
REPORT_DESCRIPTOR = bytes.fromhex(
    "06 00 ff 09 01 a1 01 09 02 15 00 26 00 ff 75 08 95 40"
    " 81 06 09 02 15 00 26 00 ff 75 08 95 40 91 06 c0"
)


# Linux sensor discovery and selection

class SensorError(ValueError):
    """A source cannot be selected or read."""


def pci_address(value):
    match = re.fullmatch(r"([0-9a-f]{4}|[0-9a-f]{8}):([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])",
                         value.lower())
    if not match or int(match[1], 16) > 0xffff:
        raise ValueError(f"invalid PCI address: {value!r}")
    return f"{int(match[1], 16):04x}:{match[2]}"


def read_nvidia(pci):
    result = subprocess.run(
        ["nvidia-smi", "--id=" + pci, "--query-gpu=pci.bus_id,temperature.gpu",
         "--format=csv,noheader,nounits"],
        capture_output=True, text=True, check=True, timeout=5,
    )
    rows = result.stdout.strip().splitlines()
    if len(rows) != 1:
        raise SensorError(f"expected one NVIDIA GPU temperature, found {len(rows)} rows")
    fields = [field.strip() for field in rows[0].split(",")]
    try:
        matches = len(fields) == 2 and pci_address(fields[0]) == pci
    except ValueError as error:
        raise SensorError(str(error)) from error
    if not matches:
        raise SensorError("nvidia-smi did not return the selected GPU")
    if not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", fields[1]):
        raise SensorError("selected GPU temperature is unavailable")
    return Decimal(fields[1])


def sysfs_text(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def resolved(path):
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def channels(chip):
    for label in chip.glob("temp[0-9]*_label"):
        yield sysfs_text(label), label.with_name(label.name.removesuffix("_label") + "_input")


def read_hwmon(inputs, description):
    if len(inputs) != 1:
        raise SensorError(f"expected one {description} channel, found {len(inputs)}")
    raw = inputs[0].read_text().strip()
    try:
        if not re.fullmatch(r"-?[0-9]+", raw):
            raise ValueError("expected integer millidegrees")
        return Decimal(int(raw)).scaleb(-3)
    except ValueError as error:
        raise SensorError(f"invalid millidegree reading for {description}: {raw!r}") from error


@dataclass(frozen=True)
class Source:
    choice: str
    driver: str
    device: Path
    label: str
    pci_identity: tuple = ()

    @property
    def description(self):
        return f"{self.driver}:{self.label}"


class Sensors:
    def __init__(self, sysfs):
        self.hwmon = sysfs / "class/hwmon"
        self.pci = sysfs / "bus/pci/devices"

    def cpu_inputs(self):
        inputs = {}
        chips = {resolved(link) for link in self.hwmon.glob("hwmon*")}
        for chip in chips - {None}:
            driver = sysfs_text(chip / "name")
            if chip.parent.name != "hwmon" or driver not in ("coretemp", "k10temp"):
                continue
            device = chip.parent.parent
            for label, path in channels(chip):
                if driver == "k10temp" and label == "Tctl":
                    try:
                        choice = pci_address(device.name)
                    except ValueError:
                        continue
                elif driver == "coretemp" and label and re.fullmatch(r"Package id [0-9]+", label):
                    choice = label.split()[-1]
                else:
                    continue
                source = Source(choice, driver, device, label)
                inputs.setdefault(source, []).append(path)
        return inputs

    def pci_device(self, pci):
        device = resolved(self.pci / pci)
        if device is None or device.name != pci:
            return None
        pci_class = sysfs_text(device / "class")
        if not pci_class or not re.fullmatch(r"0x03[0-9a-f]{4}", pci_class):
            return None
        try:
            node = device.stat()
        except OSError:
            return None
        # The PCI device node survives hwmon and driver changes. A new node
        # at the same address may be a different GPU of the same model.
        ids = tuple(sysfs_text(device / name) for name in
                    ("vendor", "device", "subsystem_vendor", "subsystem_device"))
        return device, (node.st_dev, node.st_ino, *ids)

    def gpu_source(self, pci):
        entry = self.pci_device(pci)
        if entry is None:
            return None
        device, identity = entry
        binding = resolved(device / "driver")
        if binding is None or binding.name not in ("amdgpu", "nvidia"):
            return None
        label = "edge" if binding.name == "amdgpu" else "temperature.gpu"
        return Source(pci, binding.name, device, label, identity)

    def gpu_sources(self):
        return [source for entry in self.pci.glob("*")
                if (source := self.gpu_source(entry.name)) is not None]

    def edge_inputs(self, source):
        return [path for chip in (source.device / "hwmon").glob("hwmon*")
                if resolved(chip) == chip and sysfs_text(chip / "name") == "amdgpu"
                for label, path in channels(chip) if label == source.label]

    def read_cpu(self, source):
        return read_hwmon(self.cpu_inputs().get(source, []), source.description)

    def read_gpu(self, source):
        if self.gpu_source(source.choice) != source:
            raise SensorError(f"selected GPU {source.choice} is unavailable or changed")
        if source.driver == "nvidia":
            value = read_nvidia(source.choice)
        else:
            value = read_hwmon(self.edge_inputs(source), source.description)
        if self.gpu_source(source.choice) != source:
            raise SensorError(f"selected GPU {source.choice} changed during the read")
        return value

    def list_sensors(self):
        cpus = self.cpu_inputs()
        gpus = self.gpu_sources()
        for kind, flag, sources in (("CPU", "--cpu-package", cpus),
                                    ("GPU", "--gpu-pci", gpus)):
            if not sources:
                yield f"{kind}: no supported sources"
            for source in sorted(sources, key=lambda item: (item.choice, item.description)):
                status = ""
                if source.driver == "amdgpu" and len(self.edge_inputs(source)) != 1:
                    status = " [requires one edge channel]"
                yield f"{kind} {flag} {source.choice} ({source.description}){status}"

    def cpu_reader(self, choice):
        return select_reader(self.cpu_inputs(), self.read_cpu, "CPU", "--cpu-package", choice)

    def gpu_reader(self, choice):
        if choice is None:
            candidates = [source for source in self.gpu_sources()
                          if source.driver == "nvidia" or len(self.edge_inputs(source)) == 1]
            _, read = select_reader(candidates, self.read_gpu, "GPU", "--gpu-pci", None)
            return read

        # Pin a present PCI device even when its driver has not bound yet.
        initial_device = self.pci_device(choice)
        source = None

        def read():
            nonlocal source
            if source is None:
                candidate = self.gpu_source(choice)
                if candidate is None:
                    raise SensorError(f"no supported GPU at {choice}; see --list-sensors")
                if initial_device is not None and (candidate.device, candidate.pci_identity) != initial_device:
                    raise SensorError(f"selected GPU {choice} changed; restart to select it again")
                source = candidate
            return self.read_gpu(source)

        return read


def select_reader(sources, read_source, kind, flag, choice):
    matches = [source for source in sources if choice is None or source.choice == choice]
    if len(matches) == 1:
        source = matches[0]
        return source, lambda: read_source(source)
    if matches:
        choices = ", ".join(sorted({source.choice for source in matches}))
        message = f"ambiguous {kind} sources ({choices}); use {flag} and --list-sensors"
    else:
        requested = f" matching {flag} {choice}" if choice is not None else ""
        message = f"no supported {kind} source{requested}; see --list-sensors"

    def unavailable():
        raise SensorError(message)

    return None, unavailable


def temperature_digits(value):
    if not value.is_finite():
        raise ValueError("temperature is unavailable")
    if not 0 <= value <= Decimal("99.9"):
        return MISSING_TEMPERATURE
    tenths = int(value * 10)
    return bytes((tenths // 100, tenths // 10 % 10, tenths % 10))


def build_packet(cpu, gpu):
    cpu_digits = MISSING_TEMPERATURE if cpu is None else temperature_digits(cpu)
    gpu_digits = MISSING_TEMPERATURE if gpu is None else temperature_digits(gpu)
    payload = bytes.fromhex("55 aa 01 01 06") + cpu_digits + gpu_digits
    return (payload + bytes((sum(payload) % 256,))).ljust(REPORT_SIZE, b"\0")


def usb_snapshot(device):
    config = int((device / "bConfigurationValue").read_text())
    interface = USB / f"{device.name}:{config}.0"
    if config < 1 or not interface.is_dir() or (interface / "driver").is_symlink():
        raise ValueError("USB interface 0 must exist and be unbound")
    if int((interface / "bAlternateSetting").read_text()) != 0:
        raise ValueError("USB interface 0 must use alternate setting 0")
    bus = int((device / "busnum").read_text())
    address = int((device / "devnum").read_text())
    if not (1 <= bus <= 255 and 1 <= address <= 127):
        raise ValueError("invalid USB bus or device number")
    major, minor = (int(part) for part in (device / "dev").read_text().strip().split(":"))
    return bus, address, os.makedev(major, minor), config, (device / "descriptors").read_bytes()


def verify_open_descriptor(fd, expected, config):
    # usbfs serves its cached descriptors from the opened device node.
    actual = os.pread(fd, len(expected) + 1, 0)
    if actual != expected:
        raise ValueError("open USB descriptors differ from the selected sysfs device")
    if (len(actual) < 52 or actual[:2] != b"\x12\x01" or actual[8:14] != IDENTITY
            or actual[17] != 1 or actual[18:20] != b"\x09\x02"
            or int.from_bytes(actual[20:22], "little") != len(actual) - 18
            or actual[22:24] != bytes((1, config))
            or actual[27:31] != b"\x09\x04\x00\x00" or actual[32] != 3
            or actual[36:52] != HID_AND_OUT):
        raise ValueError("USB identity or cached interface layout does not match")
    # The observed OUT endpoint comes first. Any remaining descriptors must
    # be additional interrupt IN endpoints of this same interface.
    tail = actual[52:]
    if not 1 <= actual[31] <= 2 or len(tail) != (actual[31] - 1) * 7:
        raise ValueError("unexpected USB endpoint count or descriptor length")
    if tail and (tail[:2] != b"\x07\x05" or not 0x81 <= tail[2] <= 0x8f
                 or tail[3:6] != b"\x03\x40\x00"):
        raise ValueError("unexpected USB IN endpoint layout")


def load_libusb():
    lib = C.CDLL("libusb-1.0.so.0")
    ptr, integer, uint = C.c_void_p, C.c_int, C.c_uint
    byte, word = C.c_uint8, C.c_uint16
    signatures = {
        "set_option": (integer, (ptr, integer)),
        "init": (integer, (C.POINTER(ptr),)),
        "exit": (None, (ptr,)),
        "wrap_sys_device": (integer, (ptr, C.c_ssize_t, C.POINTER(ptr))),
        "close": (None, (ptr,)),
        "kernel_driver_active": (integer, (ptr, integer)),
        "claim_interface": (integer, (ptr, integer)),
        "release_interface": (integer, (ptr, integer)),
        "control_transfer": (integer, (ptr, byte, byte, word, word, ptr, word, uint)),
        "interrupt_transfer": (integer, (ptr, byte, ptr, integer, C.POINTER(integer), uint)),
        "error_name": (C.c_char_p, (integer,)),
    }
    for name, (result, arguments) in signatures.items():
        try:
            function = getattr(lib, "libusb_" + name)
        except AttributeError as error:
            raise ValueError(str(error)) from error
        function.restype = result
        function.argtypes = arguments
    return lib


def check_usb(lib, result, operation):
    if result < 0:
        raise ValueError(f"{operation}: {lib.libusb_error_name(result).decode('ascii')}")


def transfer_report(lib, handle, packet):
    descriptor = (C.c_uint8 * len(REPORT_DESCRIPTOR))()
    # Standard interface GET_DESCRIPTOR for the HID report descriptor.
    size = lib.libusb_control_transfer(
        handle, 0x81, 0x06, 0x2200, 0, descriptor, len(descriptor), USB_TIMEOUT_MS,
    )
    check_usb(lib, size, "read HID report descriptor")
    if size != len(descriptor) or bytes(descriptor) != REPORT_DESCRIPTOR:
        raise ValueError("HID report descriptor does not match")

    data = (C.c_uint8 * REPORT_SIZE).from_buffer_copy(packet)
    transferred = C.c_int()
    result = lib.libusb_interrupt_transfer(
        handle, 0x03, data, len(data), C.byref(transferred), USB_TIMEOUT_MS,
    )
    check_usb(lib, result, f"interrupt OUT ({transferred.value}/{len(data)} bytes)")
    if result != 0 or transferred.value != len(data):
        raise ValueError(f"interrupt OUT transferred {transferred.value}/{len(data)} bytes")


def send_once(port, packet):
    device = USB / port
    snapshot = usb_snapshot(device)
    bus, address, device_number, config, cached = snapshot
    node = USB_NODES / f"{bus:03d}" / f"{address:03d}"
    fd = os.open(node, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode) or info.st_rdev != device_number:
            raise ValueError("open USB node differs from the selected sysfs device")
        verify_open_descriptor(fd, cached, config)

        lib = load_libusb()
        context, handle = C.c_void_p(), C.c_void_p()
        no_device_discovery = 2
        check_usb(lib, lib.libusb_set_option(None, no_device_discovery), "disable USB discovery")
        check_usb(lib, lib.libusb_init(C.byref(context)), "initialize libusb")
        try:
            check_usb(lib, lib.libusb_wrap_sys_device(context, fd, C.byref(handle)), "wrap USB fd")
            try:
                if usb_snapshot(device) != snapshot:
                    raise ValueError("selected USB port changed before claim")
                active = lib.libusb_kernel_driver_active(handle, 0)
                check_usb(lib, active, "check kernel driver")
                if active != 0:
                    raise ValueError("interface 0 has a kernel driver")
                check_usb(lib, lib.libusb_claim_interface(handle, 0), "claim interface 0")
                try:
                    transfer_report(lib, handle, packet)
                finally:
                    released = lib.libusb_release_interface(handle, 0)
                check_usb(lib, released, "release interface 0 after transmission")
            finally:
                lib.libusb_close(handle)
        finally:
            lib.libusb_exit(context)
    finally:
        os.close(fd)


def watch_sample(read, name, was_missing):
    try:
        value = read()
        if not value.is_finite() or not 0 <= value <= Decimal("99.9"):
            raise SensorError(f"invalid or out-of-range temperature {value}")
    except (SensorError, OSError, UnicodeError, InvalidOperation, subprocess.SubprocessError) as error:
        if not was_missing:
            print(f"{name} unavailable: {error}", file=sys.stderr, flush=True)
        return None
    if was_missing:
        print(f"{name} recovered", file=sys.stderr, flush=True)
    return value


def watch(port, read_cpu, read_gpu, cpu_name):
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    previous_handlers = {}
    last_health = None
    cpu_missing = gpu_missing = False
    try:
        for signum in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[signum] = signal.signal(signum, stop)
        while not stopping:
            started = time.monotonic()
            cpu = watch_sample(read_cpu, cpu_name, cpu_missing)
            cpu_missing = cpu is None
            if stopping:
                break
            gpu = watch_sample(read_gpu, "GPU", gpu_missing)
            gpu_missing = gpu is None
            if stopping:
                break
            packet = build_packet(cpu, gpu)
            try:
                send_once(port, packet)
            except (ValueError, OSError) as error:
                print(f"USB update failed: {error}", file=sys.stderr, flush=True)
                return 1

            now = time.monotonic()
            if last_health is None:
                print("First display update sent", flush=True)
                last_health = now
            elif now - last_health >= HEALTH_INTERVAL:
                print("Display updates active", flush=True)
                last_health = now

            if not stopping:
                remaining = started + WATCH_INTERVAL - time.monotonic()
                time.sleep(remaining if remaining > 0 else WATCH_INTERVAL)
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--usb-port", help="USB sysfs device basename, required with --send-once or --watch")
    parser.add_argument("--gpu-pci", help="GPU PCI address (domain:bus:slot.function)")
    parser.add_argument("--cpu-package", help="CPU package ID or k10temp PCI address from --list-sensors")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send-once", action="store_true", help="transmit once (default: dry run)")
    mode.add_argument("--watch", action="store_true", help="transmit about once per second")
    mode.add_argument("--list-sensors", action="store_true", help="list supported sensor choices")
    args = parser.parse_args(argv)
    if args.usb_port is not None and not re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", args.usb_port):
        parser.error("--usb-port must be a USB sysfs device basename")
    if args.usb_port is None and (args.send_once or args.watch):
        parser.error(f"{'--watch' if args.watch else '--send-once'} requires --usb-port")
    sensors = Sensors(SYSFS)
    try:
        if args.list_sensors:
            for line in sensors.list_sensors():
                print(line)
            return 0

        pci = pci_address(args.gpu_pci) if args.gpu_pci is not None else None
        cpu_source, read_cpu = sensors.cpu_reader(args.cpu_package)
        cpu_name = f"CPU {cpu_source.label}" if cpu_source else "CPU"
        read_gpu = sensors.gpu_reader(pci)
    except (ValueError, OSError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    if args.watch:
        return watch(args.usb_port, read_cpu, read_gpu, cpu_name)

    try:
        cpu, gpu = read_cpu(), read_gpu()
        packet = build_packet(cpu, gpu)
        mode = "Send once" if args.send_once else "Dry run"
        print(f"{mode} | {cpu_name} {cpu} °C | GPU {gpu} °C")
        print(f"Packet ({len(packet)} bytes): {packet.hex(' ')}", flush=True)
        if args.send_once:
            send_once(args.usb_port, packet)
            print(f"Sent {len(packet)} bytes and released interface 0.")
    except (ValueError, OSError, InvalidOperation, subprocess.SubprocessError, AttributeError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
