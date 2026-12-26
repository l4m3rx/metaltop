# metaltop

A colorful terminal monitor for Apple Silicon Macs, showing CPU, GPU, memory, swap, power, disk, and network activity while running local AI models.

![metaltop terminal interface showing CPU, GPU, unified memory, swap, chip power, disk and network graphs, and a process table](docs/screenshots/metaltop-demo.png)

*Screenshot of the running app in demo mode. All readings and processes shown are simulated.*

## Features

- CPU utilization with total and per-core views; press `1` to switch.
- GPU activity, active frequency, and estimated power.
- Unified memory usage, memory pressure, wired memory, cache, and compression.
- Swap usage and transfer rates, with graph length scaled to physical RAM.
- Estimated CPU + GPU + Neural Engine power, recent peak, and an adaptive watt scale.
- Separate read/write and receive/send histories for disk and network traffic.
- Process CPU, GPU, RSS, memory footprint, disk, and network columns, with sorting and an active-only filter.
- Plain-text snapshots, newline-delimited JSON, and a demo mode that works on Linux too.

Python's standard library and built-in macOS commands are all you need. No pip dependencies, background services, or installation scripts. The interface supports 256 colors, basic colors, monochrome, and an ASCII fallback.

## Requirements

- An Apple Silicon Mac with **native arm64 Python 3.9+** and curses support.
- A terminal at least **76 columns × 24 rows**; **120 × 36** or larger is recommended for the process table and longer labels.
- Sudo authorization for GPU, power, and per-process GPU/I/O/network sampling.

Live monitoring targets Apple Silicon macOS. Command output and available measurements vary by macOS version. Missing readings show `N/A`, never a fabricated zero. Live readings still need validation on the target Mac mini M2; local tests and the screenshot use simulated or fixture data.

## Quick start

Download or clone this repository, then open its directory in Terminal:

```sh
python3 --version
python3 -c 'import platform; print(platform.machine())'
```

The architecture should be `arm64`. With Python ready:

```sh
sudo -v
./metaltop
```

You can also run `python3 metaltop.py`. If the launcher lacks executable permission after downloading, use the Python command or run `chmod +x metaltop`.

`sudo -v` authorizes privileged sampling. The app invokes `sudo -n powermetrics`, so a password prompt never interrupts the screen. If authorization expires, quit, run `sudo -v` again, and restart. For a long session, you can run the app as root with the Python executable that works for your user:

```sh
sudo "$(command -v python3)" metaltop.py
```

CPU, RAM, swap, disk/network graphs, and the basic process table work without sudo. To skip privileged sampling deliberately:

```sh
./metaltop --no-gpu
```

To preview the interface on macOS or Linux without accessing hardware:

```sh
./metaltop --demo
```

## Keyboard controls

| Key | Action |
| --- | --- |
| `1` | Toggle total/per-core CPU graphs |
| `m` | Sort by resident memory (RSS) |
| `f` | Sort by memory footprint |
| `c` | Sort by CPU usage |
| `g` | Sort by GPU usage |
| `i` | Sort by disk I/O activity |
| `n` | Sort by network activity |
| `a` | Toggle active processes only |
| Up / Down | Scroll the process list |
| Page Up / Page Down | Scroll by a page |
| `q` / Escape | Quit |

An active process has nonzero reported CPU, GPU, disk, or network activity and is marked `*`. Memory residency alone does not count as activity. Resizing is supported; smaller terminals keep the graphs visible and hide the process table. Quitting may wait briefly for the current sample to finish.

## Useful commands

```sh
# Focus on one executable; the graphs remain system-wide.
./metaltop --filter ollama

# Show active processes and start with individual CPU cores.
./metaltop --active-only --per-core

# Refresh every two seconds and sort by memory footprint.
./metaltop --interval 2 --sort footprint

# Limit the network graph to a specific interface.
./metaltop --interface en0

# Print one snapshot, or save measurements until Ctrl+C.
./metaltop --once
./metaltop --json --once
./metaltop --json > measurements.jsonl

# See every option.
./metaltop --help
```

`--interval` accepts 0.5–60 seconds. `--sort memory|footprint|cpu|gpu|io|net`, `--filter`, and `--active-only` also apply to JSON process rows. `--limit` controls plain-text process rows; JSON includes every matching process. JSON sizes are bytes and rates are bytes/second; unavailable values are `null`.

## Reading the display

**Memory:** CPU and GPU share unified RAM. `RSS GiB` is resident memory for a process; `Foot GiB` is the footprint charged to that process by macOS. Neither combines all the helper processes belonging to an app, and shared mappings mean RSS values should not be summed to estimate total RAM usage.

**Swap:** graph length represents allocated swap relative to installed RAM. For example, 12 GiB of allocated swap on a 24 GiB Mac fills half the available graph width. Its fill and percentage represent used/allocated swap. Used/total size and In/Out rates sit together below the graph; sizes use at most two decimal places. `G` means GiB and `M/s` means MiB/s on compact labels.

**Power:** the reading estimates CPU + GPU + Apple Neural Engine consumption. It excludes other components and power supply losses, so it is not wall power. The default scale follows recent measurements; `[Peak …W]` is an observed peak, not a hardware limit. `--max-power W` sets a known chip-power display reference without changing power management.

**Process I/O and network:** percentages use capacity references, never a share of current aggregate traffic. Network capacity is detected from active, negotiated full-duplex Ethernet speeds when available. Disk maximum throughput is not guessed. Unknown capacity switches the corresponding process column to MiB/s (`IO M/s` or `NetM/s`). You can supply references explicitly:

```sh
# Examples only: replace with values appropriate to your system.
./metaltop --net-capacity-mbps 1000 --disk-capacity-mibs 2500
```

Network references use decimal Mbps; disk references use binary MiB/s. Network percentages use the busier receive/send direction for full-duplex links. Task traffic cannot be attributed to an individual drive or interface, so these are reference-normalized estimates, not exact saturation measurements. `--interface` selects the network graph only; it does not narrow per-process accounting. Wi-Fi link rates are not treated as achievable throughput limits.

For data sources, graph scales, and accounting limitations, see [Measurement sources and limitations](docs/measurements.md).

## Development

Run the checks without macOS hardware:

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile metaltop.py
./metaltop --demo --once
./metaltop --demo --json --once
```

The tests cover parsing, capacity normalization, counter deltas, unavailable metrics, process filtering, keyboard toggles, and terminal layouts. Hardware-dependent behavior still needs checking on an Apple Silicon Mac. See [Checking readings on a Mac](docs/measurements.md#checking-readings-on-a-mac) for raw diagnostic commands.

The screenshot was captured from the running curses interface using:

```sh
./metaltop --demo --interval 0.5 --disk-capacity-mibs 2500
```
