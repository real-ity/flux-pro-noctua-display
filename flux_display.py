#!/usr/bin/env python3
"""Build or send Antec Flux Pro temperature reports."""

import argparse
import ctypes as C
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

HWMON = Path("/sys/class/hwmon")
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


class SensorError(ValueError):
    """A sensor returned unusable data."""


def read_cpu():
    inputs = [
        label.with_name(label.name.replace("_label", "_input"))
        for chip in HWMON.glob("hwmon*")
        if (chip / "name").read_text().strip() == "k10temp"
        for label in chip.glob("temp[0-9]*_label")
        if label.read_text().strip() == "Tctl"
    ]
    if len(inputs) != 1:
        raise SensorError(f"expected one k10temp:Tctl sensor, found {len(inputs)}")
    raw = inputs[0].read_text().strip()
    try:
        return Decimal(int(raw)).scaleb(-3)
    except ValueError as error:
        raise SensorError(str(error)) from error


def pci_address(value):
    match = re.fullmatch(r"([0-9a-f]{4}|[0-9a-f]{8}):([0-9a-f]{2}:[0-9a-f]{2}\.[0-7])",
                         value.lower())
    if not match or int(match[1], 16) > 0xffff:
        raise ValueError(f"invalid PCI address: {value!r}")
    return f"{int(match[1], 16):04x}:{match[2]}"


def read_gpu(pci):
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


def watch(port, pci):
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
            cpu = watch_sample(read_cpu, "CPU Tctl", cpu_missing)
            cpu_missing = cpu is None
            if stopping:
                break
            gpu = watch_sample(lambda: read_gpu(pci), "GPU", gpu_missing)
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
    parser.add_argument("--gpu-pci", required=True, help="NVIDIA PCI address (domain:bus:slot.function)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--send-once", action="store_true", help="transmit once (default: dry run)")
    mode.add_argument("--watch", action="store_true", help="transmit about once per second")
    args = parser.parse_args(argv)
    if args.usb_port is not None and not re.fullmatch(r"[0-9]+-[0-9]+(?:\.[0-9]+)*", args.usb_port):
        parser.error("--usb-port must be a USB sysfs device basename")
    if args.usb_port is None and (args.send_once or args.watch):
        parser.error(f"{'--watch' if args.watch else '--send-once'} requires --usb-port")
    if args.watch:
        try:
            pci = pci_address(args.gpu_pci)
        except ValueError as error:
            parser.exit(1, f"{parser.prog}: {error}\n")
        return watch(args.usb_port, pci)

    try:
        pci = pci_address(args.gpu_pci)
        cpu, gpu = read_cpu(), read_gpu(pci)
        packet = build_packet(cpu, gpu)
        mode = "Send once" if args.send_once else "Dry run"
        print(f"{mode} | CPU Tctl {cpu} °C | GPU {gpu} °C")
        print(f"Packet ({len(packet)} bytes): {packet.hex(' ')}", flush=True)
        if args.send_once:
            send_once(args.usb_port, packet)
            print(f"Sent {len(packet)} bytes and released interface 0.")
    except (ValueError, OSError, InvalidOperation, subprocess.SubprocessError, AttributeError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
