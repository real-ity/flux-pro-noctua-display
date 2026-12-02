# Antec Flux Pro temperature display

This unofficial project reads Linux CPU and GPU temperatures and builds
64-byte reports for the Antec Flux Pro display.

## Install the script

Download `flux_display.py` from the [v0.1.0 release](https://github.com/real-ity/flux-pro-noctua-display/releases/tag/v0.1.0)
and save it in the directory where you want to run it. Python 3.10 or later
is required. For NVIDIA temperatures, make sure `nvidia-smi` is available.
Sending to the display also requires the system libusb and USB access
described below.

If you download `SHA256SUMS` alongside the script, run
`sha256sum --check SHA256SUMS` in the download directory before running it.

## Choose sensors and preview a report

List the sources Linux exposes and see their selector values.

```sh
python3 flux_display.py --list-sensors
```

The list uses CPU package identities and GPU PCI addresses. It reads sysfs
without querying temperatures, calling `nvidia-smi`, or opening USB.

| Component | Driver | Reading |
| --- | --- | --- |
| AMD CPU | [`k10temp`](https://docs.kernel.org/hwmon/k10temp.html) | `Tctl` |
| Intel CPU | [`coretemp`](https://docs.kernel.org/hwmon/coretemp.html) | `Package id N` |
| AMD GPU | [`amdgpu`](https://docs.kernel.org/gpu/amdgpu/thermal.html) | Labeled `edge` channel on the selected PCI device |
| NVIDIA GPU | `nvidia` | `nvidia-smi` temperature for the selected PCI address |

The AMD GPU needs exactly one labeled `edge` channel. Intel per-core
channels, AMD GPU junction and memory channels, Intel GPUs, and other GPU
drivers are outside the supported set.

Run without a mode flag to print the readings and packet without opening USB.

```sh
python3 flux_display.py
```

The script selects each channel automatically when it finds exactly one
supported source. If several qualify, use `--cpu-package` or `--gpu-pci`
with the value from `--list-sensors`. The CPU selector takes an Intel package
number or the PCI address of an AMD `k10temp` device. The GPU selector accepts
the full PCI address, such as `0000:01:00.0`, including the eight-digit domain
form NVIDIA reports.

```sh
python3 flux_display.py --cpu-package 0 --gpu-pci 0000:01:00.0
```

A missing, unreadable, or ambiguous sensor stops dry-run and send-once.
Only NVIDIA readings require `nvidia-smi`. Its query times out after five
seconds. The packet uses tenths of a degree, truncated toward zero. A reading
outside 0–99.9 °C encodes as `ee ee ee`.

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

Watch mode retries selected sources each cycle. An unavailable, invalid, or
out-of-range reading uses `ee ee ee` in that sensor's field. If both readings
fail, both fields carry the marker. How the physical display renders the marker
is still unverified.

Watch keeps each selection tied to its CPU package or GPU PCI device and driver.
It can recover the same source after hwmon renumbering or a temporary loss. It
will leave a lost source's field marked even if another device remains readable.
If a CPU or automatically selected GPU is absent or ambiguous at startup, the
channel stays marked until you restart with an available, unambiguous choice.
An explicit `--gpu-pci` address can recover when the driver becomes available at
that address. If Linux removes and re-enumerates the PCI device, restart watch
to select it again.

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

The tests use temporary sysfs trees, fake NVIDIA command results, and simulated
USB. They need no hardware, libusb, `nvidia-smi`, or network access.

| CPU and GPU | Hardware-free CLI coverage | Physical validation |
| --- | --- | --- |
| AMD and NVIDIA | Dry run, send once, watch | Verified on Proxmox |
| Intel and AMD | Dry run, watch | Fixture only |
| AMD and AMD | Send once, watch | Fixture only |
| Intel and NVIDIA | Dry run | Fixture only |

On Proxmox, the AMD CPU and NVIDIA GPU configuration displayed live
temperatures. Intel CPU and AMD GPU support have been exercised in fixtures.
The fixtures also cover device selection, sensor loss and recovery, and exact
packet bytes.

## License

This project is available under the [MIT License](LICENSE).

## Protocol credits

The packet layout follows [renanmt's Flux Pro protocol notes](https://github.com/renanmt/linux-flux-pro/blob/main/docs/PROTOCOL.md).
[Nish Tahir's earlier iUnity investigation](https://nishtahir.com/building-an-ubuntu-service-for-my-antec-flux-display/)
documented the same packet family.
