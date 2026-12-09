# Antec Flux Pro temperature display

This unofficial project reads Linux CPU and GPU temperatures and builds
64-byte reports for the Antec Flux Pro display.

## Install the script

Download `flux_display.py` from the [latest release](https://github.com/real-ity/flux-pro-noctua-display/releases/latest)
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

When a channel has exactly one supported source, the script selects it.
Selection counts sources before it reads them. A GPU bound to `nvidia` counts
even if `nvidia-smi` is missing. An `amdgpu` GPU counts only with exactly one
`edge` channel.

If more than one source qualifies, pass `--cpu-package` or `--gpu-pci` with a
value copied from `--list-sensors`. The CPU selector takes an Intel package
number or the PCI address of an AMD `k10temp` device, written exactly as
`--list-sensors` prints it. The GPU selector takes a PCI address with its
domain, such as `0000:01:00.0`. It also accepts the eight-digit domain form
that NVIDIA reports. `lspci` omits the domain unless you pass `-D`.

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

Use `--send-once` to transmit once. Replace `USB_SYSFS_PORT` with the display's
device directory name under `/sys/bus/usb/devices`, such as `3-5`. To find it,
print the directories whose USB vendor ID is `2022`:

```sh
grep -l '^2022$' /sys/bus/usb/devices/*/idVendor | xargs -n1 dirname | xargs -n1 basename
```

```sh
python3 flux_display.py --gpu-pci GPU_PCI_ADDRESS --usb-port USB_SYSFS_PORT --send-once
```

The script does not set up device access. Before you send, make sure of the
following:

- The user running the script can read and write the display's node under
  `/dev/bus/usb`. Regular users usually need a udev rule for that.
- Interface 0 is unbound. If
  `/sys/bus/usb/devices/USB_SYSFS_PORT:1.0/driver` exists, a kernel driver owns
  the interface and the send stops.
- The system has `libusb-1.0.so.0` from libusb 1.0.23 or later. Older versions
  lack `libusb_wrap_sys_device` and the no-discovery option.

The sender requires USB ID `2022:0522`, device revision `0006`, and interface 0
at alternate setting 0. The message "USB interface 0 must exist and be
unbound" also appears when `--usb-port` names the wrong device. The sender checks the opened device's cached descriptors before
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
leaves a lost source's field marked even if another device remains readable.
If the CPU source is absent or ambiguous at startup, its channel stays marked
until you restart with an available, unambiguous choice, with or without
`--cpu-package`. An automatically selected GPU behaves the same way.
An explicit `--gpu-pci` address can recover when the driver becomes available at
that address. If Linux removes and re-enumerates the PCI device, restart watch
to select it again.

The process logs the first successful transfer, a health message about once per
minute, and sensor loss and recovery. A failed USB update exits with a nonzero
status. SIGTERM and SIGINT let any in-progress USB update finish and release the
interface before the process exits.

### Run watch mode as a systemd service

Watch mode exits on the first failed USB update, so the service needs a restart
policy. A minimal unit looks like this:

```ini
[Unit]
Description=Antec Flux Pro temperature display

[Service]
ExecStart=/usr/bin/python3 /absolute/path/to/flux_display.py --gpu-pci GPU_PCI_ADDRESS --usb-port USB_SYSFS_PORT --watch
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Use the script's absolute path. If the host has more than one CPU source, add
`--cpu-package`. Without `User=`, the service runs as root. If you set `User=`,
that user needs the USB access described in
[Send one report](#send-one-report).
Save the unit as `/etc/systemd/system/flux-display.service`, then run
`systemctl daemon-reload` and `systemctl enable --now flux-display.service`.

If an existing unit already runs a shell loop, replace only its `ExecStart`
and keep its user, device access, and restart settings. In a systemd drop-in,
put an empty `ExecStart=` before the new line to clear the original command.

#### Start the service after the NVIDIA device nodes exist

Skip this step if the host has no NVIDIA GPU. Also skip it if the unit does not
use path-based `DeviceAllow=` entries for NVIDIA device nodes.

If the display unit starts before `/dev/nvidia0` and `/dev/nvidiactl` exist,
systemd can leave those nodes out of the unit's device allowlist. They stay out
until the display unit restarts. Until then, `nvidia-smi` cannot read the GPU,
and the script sends the missing-reading marker `ee ee ee` in the GPU field of
each USB report.

To order the display unit after NVIDIA device setup, open a drop-in for it. If
your unit has a different name, use that name:

```sh
sudo systemctl edit flux-display.service
```

Add these lines and save:

```ini
[Unit]
Wants=nvidia-persistenced.service
After=nvidia-persistenced.service
```

The drop-in works only if `nvidia-persistenced.service` is installed and the
NVIDIA device nodes exist by the time it finishes starting. If your
installation uses a different unit to make the nodes ready, name that unit
instead.

If the display unit is already running, reload systemd and restart only the
display unit:

```sh
sudo systemctl daemon-reload
sudo systemctl restart flux-display.service
```

To check the result, read the unit's recent log:

```sh
journalctl -u flux-display.service -n 20 --no-pager
```

Read only the lines after the unit's latest `Started` line. Earlier lines can
hold errors from before the restart. The new lines should include
`First display update sent` and no `GPU unavailable` line.

The drop-in requests the NVIDIA service and orders the display unit after it.
The minimal unit above stays the same, and the drop-in grants no new device
access.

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
| AMD and AMD | Dry run, send once, watch | Fixture only |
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
