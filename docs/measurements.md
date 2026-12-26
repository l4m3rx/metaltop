# Measurement sources and limitations

[Back to README](../README.md)


| Measurement | Source and interpretation |
| --- | --- |
| CPU load | Public Mach `host_statistics(HOST_CPU_LOAD_INFO)` counters, using user + system + nice tick deltas across all cores, normalized to 0–100%. The measurement window covers GPU sampling, with a minimum 100 ms window when GPU sampling is disabled or fails. Does not require sudo. |
| CPU cores | Press `1` to toggle total/per-core CPU views; `--per-core` selects the starting view. Interactive mode samples both views so switching is immediate. Core meters use public Mach `host_processor_info(PROCESSOR_CPU_LOAD_INFO)` counters with per-core deltas, each normalized to 0–100%. Meters use green user time, red system time, and muted idle cells. Labels are macOS logical CPU indices, not inferred performance/efficiency cluster labels. The aggregate CPU meter remains visible. Missing core counters show unavailable without disabling aggregate CPU monitoring. |
| Chip power | `powermetrics` CPU, GPU, and Apple Neural Engine estimates in watts. The combined value is the explicitly reported `Combined Power (CPU + GPU + ANE)` reading; missing totals remain unavailable rather than being replaced with a partial sum. This excludes other system components, power supply losses, and peripherals; it is not wall power. The default watt scale is recalculated from the latest 60 samples: recent observed peak plus 25% headroom, rounded upward to readable increments, with a minimum 0–10 W range. New high readings immediately expand the range; expired peaks allow it to shrink. The scale is labeled auto. A known chip-power limit can be supplied with `--max-power W`, giving a fixed 0–W scale labeled fixed. This is a display reference, not a power-management setting; readings above a fixed reference still display their actual numeric value while the graph saturates. |
| Unified RAM | `hw.memsize` and `vm_stat`. The CPU and GPU share physical memory; there is no separate pool of VRAM to add to RAM. |
| RAM used | Estimate of application pages plus wired pages and physical compressor storage. Application pages are active + inactive + speculative − file-backed − purgeable pages, clamped at zero. Used is capped at total RAM. This is not an exact reproduction of Activity Monitor's accounting. |
| Compressed | Physical pages occupied by the compressor, not the larger logical size of the compressed data. |
| Cache | File-backed + purgeable pages, an approximate reclaimable category; categories shown are not an additive partition of total RAM. |
| Memory pressure | `kern.memorystatus_vm_pressure_level`: normal, warning, or critical. Shows unknown if macOS doesn't expose this value. It is not inferred from free RAM. |
| Swap | `vm.swapusage` for allocated swap usage, plus `vm_stat` swap-in/out deltas divided by actual elapsed time. Rates appear after the second sample. |
| Disk I/O | Read/write byte counters from `ioreg -a -r -c IOBlockStorageDriver -d 1`, divided by actual elapsed time. Aggregates reporting storage drivers across the system; no sudo required. The first snapshot measures over the CPU/GPU sampling window; later rates use consecutive counter snapshots. New, removed, or reset devices cannot contribute their lifetime totals as a rate spike. This is storage throughput, not disk busy percentage, network traffic, or per-process I/O; cache hits do not necessarily reach storage. Missing counters appear unavailable. JSON uses `disk_read_rate` and `disk_write_rate` in bytes/second. |
| Network I/O | `netstat -ibn` link-layer byte-counter deltas divided by actual elapsed time; no sudo required. Counts each link once, ignoring repeated IP-address rows. Defaults to `en*` Ethernet/Wi-Fi links, excluding loopback, bridges, and VPN tunnels from that aggregate. `--interface NAME` selects one link explicitly, including a VPN or loopback interface if desired. Interface resets, arrivals, and removals are handled without lifetime-counter spikes. This is interface traffic, not per-process bandwidth, Internet-only traffic, or link-capacity utilization. An interface with a new link identity needs a baseline before contributing. JSON uses `network_receive_rate` and `network_send_rate` in bytes/second. |
| GPU active | `powermetrics --samplers cpu_power,gpu_power`: GPU hardware active residency, the fraction of the interval the GPU was active. It is a useful busy-time indicator, not a measure of arithmetic throughput or memory bandwidth saturation. |
| GPU power / frequency | Estimated GPU power and hardware active frequency, when reported by `powermetrics`. GPU history contains the latest 60 samples. |
| Process RSS | Resident pages reported by `ps`, converted from KiB to GiB. Shared mappings can appear in more than one process, so do not sum RSS to estimate total used memory. This is not a per-process Metal allocation or Activity Monitor's memory footprint. |
| Process footprint | `Foot GiB` is `proc_pid_rusage(RUSAGE_INFO_V0).ri_phys_footprint`, in GiB. It shows the memory footprint charged by macOS to that process and is closer to Activity Monitor memory accounting than RSS. It can include accounting for compressed memory and GPU resources on Apple Silicon. It is still per process, not an aggregation of every helper belonging to an app, and is not an isolated GPU allocation meter. Permission failures or exited processes show N/A; RSS is never substituted. JSON exposes `footprint` in bytes. |
| Process CPU% | `ps`'s process CPU estimate; can exceed 100% across multiple cores. Its averaging window differs from the GPU sample interval. |
| Process GPU data (JSON only) | Task GPU accounting is retained as `gpu_percent` in JSON when reported, but is omitted from the process table because it can report zero on supported workloads. It is not a reliable per-process utilization indicator. The system-wide GPU graph remains available. |
| Process IO% / IO M/s | With `--disk-capacity-mibs`, process read + write throughput divided by that measured reference, times 100. Disk counters do not provide a reliable maximum throughput, so without a reference the column becomes `IO M/s` (MiB/s). This is throughput relative to a reference, not disk busy time; cache behavior, mixed reads/writes, and multiple drives affect its meaning. |
| Process Net% / NetM/s | The busier of the process's receive/send rates divided by a full-duplex capacity reference, times 100. The reference defaults to the sum of active `en*` Ethernet links' negotiated full-duplex speeds, refreshed through `ifconfig -a` on every sample. If any active `en*` link lacks a usable Ethernet speed (including Wi-Fi), automatic capacity remains unknown and the column becomes `NetM/s` (combined receive + send MiB/s). `--net-capacity-mbps` supplies an explicit reference instead. |

Process traffic is **never divided by current aggregate traffic or the busiest observed sample**. Task byte counts are divided by the actual elapsed time reported by `powermetrics`; missing elapsed time or fields produce N/A. Full-duplex network percentages use the busier direction, so receiving and sending at the reference speed simultaneously means 100%. Values are not clipped at 100%: task accounting, local traffic, and an undersized reference can exceed it. Filtering the process list does not change percentages.

These are **system-wide capacity references**, not exact per-drive/per-interface saturation. Task counters cover all reported task traffic, including loopback and other interfaces, and cannot be attributed to the interface selected by `--interface` for the network graph. A Wi-Fi physical link rate is not treated as an achievable throughput maximum. Ethernet line rate also includes protocol overhead and is not an Internet speed measurement. No disk benchmark runs automatically. The screen footer identifies the references and units in use. JSON exposes capacities and all four per-process directional rates in bytes/second, with unknown capacities and percentages as null.

The active-only filter includes processes with any nonzero reported CPU%, GPU%, disk rate, or network rate, even when capacity is unknown. Memory residency alone does not count as activity; unknown fields do not count as activity. CPU% uses the averaging window reported by ps, so this is not an instantaneous scheduler-state filter. The `*` marker identifies active rows. Per-process fields come from `powermetrics --samplers tasks,cpu_power,gpu_power --show-process-gpu --show-process-io --show-process-netstats` and are matched to the process table by PID and executable name. Unrecognized/missing task fields remain N/A. If macOS rejects the extra task flags, the monitor falls back to power-only sampling. All commands sample independently, so each snapshot is approximate rather than atomic. Task rates may differ from physical disk and interface counters; they are not derived from those graph totals.

For AI workloads, watch GPU busy time together with memory pressure, compression, and **sustained swap activity**. A high GPU percentage shows activity; it does not establish that inference is compute-bound. Token throughput, model weights, context size, KV cache usage, and runtime-specific Metal allocations require instrumentation from the model runner and are not reported here.

## Power scale and hardware limits

The power display measures the reported CPU + GPU + Apple Neural Engine total, not wall power. The automatic ceiling follows the latest 60 displayed samples with 25% headroom and a minimum 10 W range. A recent peak is not a hardware limit. `--max-power W` overrides the display range; it does not change power management.

Apple's [M2 Mac mini consumption test](https://support.apple.com/en-ie/103253) lists 50 W under CPU-max testing, while its [technical specifications](https://support.apple.com/en-ie/111837) list a 150 W maximum continuous system rating. Neither is a maximum for the CPU + GPU + ANE reading, so neither is used as the automatic ceiling.

## Graph colors and scales

- CPU: green user time, red system time, muted idle cells. CPU and GPU history use a 0–100% range.
- GPU: green below 65% active residency, red at 65% and above.
- RAM: green application memory, gold wired memory, rose compressed memory.
- Swap: rose; graph length is allocated swap relative to physical RAM, capped at the available width. Fill and percentage are used swap relative to allocated swap. Both are recalculated from each snapshot.
- Power: green CPU, violet GPU, rose Neural Engine; the meter and history share the displayed watt range.
- Disk and network: separate green read/receive and red write/send traces. Each panel has its own shared positive range based on the latest 60 samples, with a minimum 1 MiB/s ceiling. The 60-sample histories scale across the full available graph width; narrow views retain each bucket's peak. Muted dots mark history that has not been collected or is unavailable.

The palette avoids cyan, including its basic-color fallback. Unicode has an ASCII fallback, and terminals without color remain usable. On narrow screens G means GiB and M/s means MiB/s. Wired/cache/compressed memory sits above swap; used/allocated swap and Swap In/Out rates sit together below the graph, wrapping when necessary. Swap sizes use at most two decimal places; only the percentage remains alongside the graph.

## Checking readings on a Mac

Live hardware readings still need validation on the target Mac mini M2. Compare with Activity Monitor and inspect raw samples when troubleshooting:

```sh
sudo /usr/bin/powermetrics --samplers cpu_power,gpu_power -i 1000 -n 1
sudo /usr/bin/powermetrics --samplers tasks,cpu_power,gpu_power --show-process-gpu --show-process-io --show-process-netstats -i 1000 -n 1
/usr/bin/vm_stat
/usr/sbin/sysctl vm.swapusage kern.memorystatus_vm_pressure_level
```

References: [Apple Mach CPU counter definitions](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/mach/host_info.h), [Apple unified memory](https://developer.apple.com/documentation/metal/mtldevice/hasunifiedmemory), [Apple GPU working set guidance](https://developer.apple.com/documentation/metal/mtldevice/recommendedmaxworkingsetsize), and command manuals available locally via `man powermetrics`, `man vm_stat`, and `man ps`.
