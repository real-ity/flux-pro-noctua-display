# Antec Flux Pro temperature display

`flux_display.py` reads AMD CPU and NVIDIA GPU temperatures on Linux and
builds 64-byte reports for the case display. The default dry run prints
the readings and packet without opening a USB device.

## Preview a report

Use Python 3.10 or later on a system with one readable `k10temp:Tctl` sensor
and an existing `nvidia-smi`. Replace `GPU_PCI_ADDRESS` with the GPU's full
PCI address in domain:bus:slot.function form.

```sh
python3 flux_display.py --gpu-pci GPU_PCI_ADDRESS
```

A missing, unreadable, or ambiguous sensor stops the run. The NVIDIA query
times out after five seconds. The packet uses tenths of a degree, truncated
toward zero. A reading outside 0–99.9 °C encodes as `ee ee ee`.

For 42.5 °C CPU and 63.2 °C GPU, the packet starts with
`55 aa 01 01 06 04 02 05 06 03 02 1d` and ends with 52 zero bytes.

## Send one report

Use `--send-once` to transmit once. Replace `USB_SYSFS_PORT` with the device's
directory name under `/sys/bus/usb/devices`. Use the device entry, which has
`busnum` and `devnum` files. The send requires read and write access to the
corresponding `/dev/bus/usb` node and system `libusb-1.0.so.0` with
`libusb_wrap_sys_device` and the no-discovery option.

```sh
python3 flux_display.py --gpu-pci GPU_PCI_ADDRESS --usb-port USB_SYSFS_PORT --send-once
```

The sender requires USB ID `2022:0522`, device revision `0006`, and an
unbound interface 0. It checks the opened device's cached descriptors before
claiming the interface, then reads and checks the HID report descriptor. It
sends one 64-byte interrupt OUT transfer to endpoint `0x03` and checks the
transferred byte count. The descriptor read and the transfer each have a
one-second timeout. The script releases the interface and closes the device
after the attempt, leaving driver binding and USB configuration to Linux.

## Update the display continuously

Use `--watch` with `--usb-port` to send about one report per second.
`--watch` and `--send-once` are mutually exclusive.

```sh
python3 flux_display.py --gpu-pci GPU_PCI_ADDRESS --usb-port USB_SYSFS_PORT --watch
```

Each update uses the same USB checks and claim and release as a one-shot send.
A slow update can delay the next report. The loop skips catch-up sends.

Watch mode retries both sensors each cycle. An unavailable, invalid, or
out-of-range reading uses `ee ee ee` for that sensor's field. If both readings
fail, both fields carry the marker. How the physical display renders the marker
is still unverified.

The process logs the first successful transfer, a health message about once per
minute, and sensor loss and recovery. A failed USB update exits with a nonzero
status. SIGTERM and SIGINT let any in-progress USB update finish and release the
interface before the process exits.

### Run watch mode from the existing service

When deploying watch mode, replace the shell loop in the existing unit's
`ExecStart` with the Python command below. Use the deployed script's absolute
path and the GPU PCI address and USB sysfs port already configured for the host.

```ini
ExecStart=/usr/bin/python3 /absolute/path/to/flux_display.py --gpu-pci GPU_PCI_ADDRESS --usb-port USB_SYSFS_PORT --watch
```

Keep the existing service user, device access settings, udev rules, and restart
policy. If you use a systemd drop-in, put an empty `ExecStart=` before the new
line to clear the original command.

## Run the tests

```sh
python3 -B -m unittest -v
```

The tests use fixed readings and simulated USB descriptors. They need no
display, GPU, or libusb.

## Protocol credits

The packet layout follows [renanmt's Flux Pro protocol notes](https://github.com/renanmt/linux-flux-pro/blob/main/docs/PROTOCOL.md).
[Nish Tahir's earlier iUnity investigation](https://nishtahir.com/building-an-ubuntu-service-for-my-antec-flux-display/)
documented the same packet family.
