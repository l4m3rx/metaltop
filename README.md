# metaltop

A colorful terminal monitor for Apple Silicon Macs, showing CPU, GPU, memory, swap, power, disk, and network activity while running local AI models.

![metaltop terminal interface showing CPU, GPU, unified memory, swap, chip power, disk and network graphs, and a process table](docs/screenshots/metaltop-demo.png)

*Screenshot of the running app in demo mode. All readings and processes shown are simulated.*

## Features

- CPU utilization with total and per-core views; press `1` to switch.
- Session average/peak CPU, GPU, and used RAM, plus estimated chip energy consumed in Wh in text/JSON output.
- macOS thermal status with nominal, fair, serious, and critical indicators.
- GPU activity, active frequency, and estimated power.
- Unified memory usage, memory pressure, wired memory, cache, and compression.
- Swap usage and transfer rates, with graph length scaled to physical RAM.
- Power breakdown for CPU, GPU, Neural Engine, and optional “Other” system consumption, with separate chip/system histories and a shared adaptive watt scale.
- Separate read/write and receive/send histories for disk and network traffic.
- Process CPU, RSS, memory footprint, disk, and network columns, with sorting, an active-only filter, and a toggleable parent/child tree.
- Plain-text snapshots, newline-delimited JSON, and a demo mode that works on Linux too.

Python's standard library and built-in macOS commands are all you need. No pip dependencies, background services, or installation scripts. The interface supports 256 colors, basic colors, monochrome, and an ASCII fallback.

## Requirements

- An Apple **M-series Mac** (base, Pro, Max, or Ultra) with **native arm64 Python 3.9+** and curses support.
- A terminal at least **76 columns × 24 rows**; **120 × 36** or larger is recommended for the process table and longer labels.
- Sudo authorization for GPU, power, and per-process I/O/network sampling.

The app uses runtime capabilities rather than an M-chip allowlist: core count, installed RAM, and model name are discovered from macOS. Wide terminals use additional core columns for larger chips. Unsupported `powermetrics` flags/samplers are removed individually and remembered for the session, preserving the measurements that are supported. Native arm64 Python is required; Intel Macs are outside the live-monitoring target.

Command output and sensor availability vary by macOS release and hardware. Missing readings show `N/A`, never a fabricated zero. Live hardware readings still need validation across Apple Silicon Macs; local tests and the screenshot use simulated or fixture data and do not certify every model.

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
| `t` | Toggle process tree / flat list |
| `h` | Show/hide thermal status |
| `m` | Sort by resident memory (RSS) |
| `f` | Sort by memory footprint |
| `c` | Sort by CPU usage |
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

# Start with parent/child process relationships visible.
./metaltop --tree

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

`--interval` accepts 0.5–60 seconds. `--sort memory|footprint|cpu|io|net`, `--filter`, and `--active-only` also apply to JSON process rows. `--limit` controls plain-text process rows; JSON includes every matching process. JSON sizes are bytes and rates are bytes/second; unavailable values are `null`.

## Reading the display

**Thermal status:** macOS reports nominal, fair, serious, or critical thermal state. This is a pressure indicator, not a temperature measurement or a direct report of CPU/GPU clock throttling. `h` shows/hides it; `--no-thermal` starts with it hidden. Unavailable readings show N/A.

**Session statistics:** CPU and GPU average/peak values appear above their graphs. Used-RAM average/peak appears on the memory heading. These cover the whole running session, independent of the 60-sample graph history, and skip unavailable readings. Averages are means of valid samples, not time-weighted averages. On narrow screens, memory pressure moves into the RAM panel title to keep the statistics visible.

**Process tree:** `t` switches between a flat sorted list and parent/child relationships. Sorting applies to roots and siblings in tree mode. Filters still apply; a child becomes a root if its parent is filtered out or has exited. Every row retains its own measurements; parent memory/CPU values do not include children. `--tree` also applies to plain text and JSON, where each process includes `ppid` and `tree_prefix`.

**Memory:** CPU and GPU share unified RAM. `RSS GiB` is resident memory for a process; `Foot GiB` is the footprint charged to that process by macOS. Neither combines all the helper processes belonging to an app, and shared mappings mean RSS values should not be summed to estimate total RAM usage.

**Swap:** graph length represents allocated swap relative to installed RAM. For example, 12 GiB of allocated swap on a 24 GiB Mac fills half the available graph width. Its fill and percentage represent used/allocated swap. Used/total size and In/Out rates sit together below the graph; sizes use at most two decimal places. `G` means GiB and `M/s` means MiB/s on compact labels.

**Power:** CPU, GPU, and Neural Engine readings share one line, followed by Other when available. Narrow screens shorten Neural Engine to ANE and may share the watt unit and reduce decimal precision to fit all four readings. The line below shows **Total system power** from the AppleSMC `PSTR` sensor when available, otherwise N/A. This optional sensor reports system DC power, not a measurement at the wall outlet. Its undocumented interface and availability vary by hardware/macOS; unsupported formats, access failures, and invalid or zero readings show N/A. Both 32-bit float and 48.16 fixed-point sensor formats are supported. The system value is never replaced with the chip sum. JSON exposes it as `system_watts`, with details in `system_power_status`.

The stacked bar shows CPU, GPU, and Neural Engine. When system and chip readings permit it, an amber fourth segment shows **Other = total system power − reported chip power**. The system total is not added as another segment, so chip consumption is counted once. Chip component shares are proportionally reconciled to the explicitly reported combined chip budget when they differ. If system power is absent, only the three chip components appear. An unknown chip budget or a system reading below chip power leaves Other unavailable instead of inventing or displaying a negative residual.

Two side-by-side histories on the same line below the bar show **Chip** power and **Total** system power over the latest 60 displayed samples, sharing the bar’s watt scale. Missing history is muted, and a missing current total shows N/A; chip power is never substituted for total-system history. Automatic scaling follows the displayed chip/system readings. `--max-power W` fixes the display range for both graphs and the bar, not a hardware power limit.

The chip headline estimates CPU + GPU + Apple Neural Engine consumption. It excludes other components and power supply losses, so it is not wall power. The default scale follows recent measurements; `[Chip Peak …W]` shows the observed chip peak; the white `[Peak …W]` shows the observed total-system peak, or N/A if no system reading is available. Both use the latest 60 displayed samples and are not hardware limits. Narrow panels may show only the peak labels to keep them visible. Session energy is available in text/JSON output. It integrates consecutive valid chip-power readings using monotonic elapsed time, beginning at the first power reading. Missing readings break the integration: unavailable intervals are excluded, not counted as zero. Energy is therefore an estimate over observed intervals, not a complete wall-energy measurement. JSON includes `energy_seconds` so coverage can be checked.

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

The tests cover parsing, capacity normalization, counter deltas, unavailable metrics, process trees and filtering, thermal state handling, session averages/peaks and energy integration, read-only SMC sensor formats and failure handling, power residuals, runtime sampler negotiation, keyboard toggles, and adaptive core layouts. Hardware-dependent behavior still needs checking on an Apple Silicon Mac. See [Checking readings on a Mac](docs/measurements.md#checking-readings-on-a-mac) for raw diagnostic commands.

The renderer batches adjacent graph cells with matching colors and reuses process ordering until a new sample or selection change. Sampling and refresh intervals remain unchanged. To measure renderer CPU time and draw calls with a synthetic 1,000-process workload, run `python3 tools/benchmark_render.py`. This excludes native collection and terminal-emulator costs; `--module /path/to/metaltop.py` allows comparison with another version.

The screenshot was captured from the running curses interface using:

```sh
./metaltop --demo --tree --interval 0.5 --disk-capacity-mibs 2500
```
