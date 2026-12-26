#!/usr/bin/env python3
"""A dependency-free Apple Silicon workload monitor. Python 3.9+."""

import argparse
import ctypes
import curses
import datetime
import json
import math
import os
import platform
import plistlib
import re
import subprocess
import struct
import sys
import textwrap
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Optional
from xml.parsers.expat import ExpatError


GIB = 1024 ** 3


@dataclass
class Process:
    pid: int
    cpu: float
    rss: int
    command: str
    gpu_percent: Optional[float] = None
    io_percent: Optional[float] = None
    net_percent: Optional[float] = None
    footprint: Optional[int] = None
    io_read_rate: Optional[float] = None
    io_write_rate: Optional[float] = None
    net_receive_rate: Optional[float] = None
    net_send_rate: Optional[float] = None
    ppid: Optional[int] = None


@dataclass
class Snapshot:
    timestamp: float = 0
    cpu_percent: Optional[float] = None
    cpu_user: Optional[float] = None
    cpu_system: Optional[float] = None
    cpu_cores: list = field(default_factory=list)
    total: int = 0
    used: int = 0
    wired: int = 0
    compressed: int = 0
    cached: int = 0
    free: int = 0
    pressure: str = "unknown"
    swap_used: Optional[int] = None
    swap_total: Optional[int] = None
    swap_in_rate: Optional[float] = None
    swap_out_rate: Optional[float] = None
    gpu_percent: Optional[float] = None
    gpu_watts: Optional[float] = None
    gpu_mhz: Optional[float] = None
    gpu_status: str = "Waiting for first sample"
    cpu_watts: Optional[float] = None
    ane_watts: Optional[float] = None
    combined_watts: Optional[float] = None
    system_watts: Optional[float] = None
    system_power_status: str = "System power sensor unavailable"
    power_status: str = "Waiting for first sample"
    disk_read_rate: Optional[float] = None
    disk_write_rate: Optional[float] = None
    disk_status: str = "Waiting for first sample"
    network_receive_rate: Optional[float] = None
    network_send_rate: Optional[float] = None
    network_status: str = "Waiting for first sample"
    disk_capacity_rate: Optional[float] = None
    network_capacity_rate: Optional[float] = None
    network_capacity_source: str = "Unknown"
    thermal_state: str = "unknown"
    thermal_status: str = "Thermal state unavailable"
    cpu_average: Optional[float] = None
    cpu_peak: Optional[float] = None
    gpu_average: Optional[float] = None
    gpu_peak: Optional[float] = None
    memory_average: Optional[float] = None
    memory_peak: Optional[int] = None
    energy_wh: Optional[float] = None
    energy_seconds: float = 0
    process_status: str = "Per-process GPU/I/O/network metrics unavailable"
    processes: list = field(default_factory=list)
    errors: list = field(default_factory=list)


def run(command, timeout=4):
    """Use a fixed locale and bounded commands; never invoke a shell."""
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().replace("\n", " ")
        raise RuntimeError(detail[:240] or f"{command[0]} exited {result.returncode}")
    return result.stdout


def parse_vm_stat(text):
    match = re.search(r"page size of (\d+) bytes", text)
    if not match:
        raise ValueError("vm_stat page size missing")
    size = int(match[1])
    pages = {name.strip().strip('"'): int(value)
             for name, value in re.findall(r"^([^:\n]+):\s+(\d+)\.", text, re.M)}
    for required in ("Pages active", "Pages inactive", "Pages wired down",
                     "Pages occupied by compressor", "File-backed pages"):
        if required not in pages:
            raise ValueError(f"vm_stat missing {required}")
    return size, pages


def memory_values(text, total):
    size, pages = parse_vm_stat(text)
    value = lambda key: pages.get(key, 0) * size
    # File-backed and purgeable pages are reclaimable; compressor storage is
    # physical RAM, whereas 'Pages stored in compressor' is logical data size.
    cached = value("File-backed pages") + value("Pages purgeable")
    app = max(0, value("Pages active") + value("Pages inactive")
              + value("Pages speculative") - cached)
    wired = value("Pages wired down")
    compressed = value("Pages occupied by compressor")
    return dict(total=total, used=min(total, app + wired + compressed),
                wired=wired, compressed=compressed, cached=cached,
                free=value("Pages free") + value("Pages speculative")), size, pages


def parse_swap(text):
    def amount(name):
        match = re.search(rf"\b{name}\s*=\s*([\d.]+)([KMGT]?)", text)
        if not match:
            raise ValueError(f"swap {name} missing")
        return int(float(match[1]) * 1024 ** (" KMGT".index(match[2]) if match[2] else 0))
    return amount("used"), amount("total")


def read_power_watts(text, label):
    match = re.search(rf"^\s*{label}:\s*([+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*(mW|W)\b", text, re.M | re.I)
    if not match:
        return None
    value = float(match[1]) / (1000 if match[2].lower() == "mw" else 1)
    return value if math.isfinite(value) and value >= 0 else None


def parse_gpu(text):
    def number(pattern):
        match = re.search(pattern, text, re.I)
        return float(match[1]) if match else None
    percent = number(r"GPU (?:HW )?active residency:\s*([\d.]+)%")
    frequency = re.search(r"GPU (?:HW )?active frequency:\s*([\d.]+)\s*(MHz|GHz)\b", text, re.I)
    mhz = float(frequency[1]) * (1000 if frequency[2].lower() == "ghz" else 1) if frequency else None
    watts = read_power_watts(text, "GPU Power")
    if percent is not None and not 0 <= percent <= 100:
        percent = None
    return dict(gpu_percent=percent, gpu_watts=watts, gpu_mhz=mhz)


def parse_power(text):
    def watts(label):
        return read_power_watts(text, label)
    # Do not silently substitute a partial sum for the reported combined value.
    return dict(cpu_watts=watts("CPU Power"), ane_watts=watts("ANE Power"),
                combined_watts=watts(r"Combined Power \(CPU \+ GPU \+ ANE\)"))


def capacity_percent(incoming, outgoing, capacity, duplex=False):
    """Normalize throughput to a reference, never to current system traffic."""
    if incoming is None or outgoing is None or capacity is None or capacity <= 0:
        return None
    throughput = max(incoming, outgoing) if duplex else incoming + outgoing
    return throughput / capacity * 100


def parse_network_capacity(text):
    """Sum negotiated full-duplex Ethernet speeds; incomplete data stays unknown.

    Task traffic is system-wide, so this is a capacity reference, not attribution
    to one interface. Wi-Fi's physical data rate is not a usable throughput cap.
    """
    total = 0
    for block in re.split(r"(?=^\S[^\n]*: flags=)", text, flags=re.M):
        if not re.match(r"en\d+: flags=", block) or not re.search(r"^\s*status: active\s*$", block, re.M):
            continue
        media = re.search(r"^\s*media:.*?\(([^\n]+)\)", block, re.M)
        speed = re.search(r"(\d+(?:\.\d+)?)(G)?base", media[1], re.I) if media else None
        if not speed or "full-duplex" not in media[1]:
            return None
        total += float(speed[1]) * (1000 if speed[2] else 1) * 1_000_000 / 8
    return total or None


def process_traffic(process, kind, capacity):
    if capacity is not None:
        return getattr(process, "io_percent" if kind == "io" else "net_percent")
    fields = ("io_read_rate", "io_write_rate") if kind == "io" else ("net_receive_rate", "net_send_rate")
    values = [getattr(process, name) for name in fields]
    return sum(values) / 1024 ** 2 if all(value is not None for value in values) else None


def traffic_labels(snapshot):
    return ("IO%" if snapshot.disk_capacity_rate is not None else "IO M/s",
            "Net%" if snapshot.network_capacity_rate is not None else "NetM/s")


def traffic_status(snapshot):
    disk = (f"IO% ref {snapshot.disk_capacity_rate / 1024 ** 2:g} MiB/s"
            if snapshot.disk_capacity_rate is not None else "IO M/s=MiB/s")
    net = (f"Net% ref {snapshot.network_capacity_rate * 8 / 1e6:g} Mbps"
           if snapshot.network_capacity_rate is not None else "NetM/s=MiB/s")
    return f"{disk}; {net}; refs are system-wide estimates"


def parse_task_metrics(text, disk_capacity=None, net_capacity=None):
    """Parse named, fixed-width powermetrics task columns conservatively."""
    metrics = {}
    elapsed = re.search(r"\((\d+(?:\.\d+)?)ms elapsed\)", text)
    seconds = float(elapsed[1]) / 1000 if elapsed else 0
    if not math.isfinite(seconds):
        seconds = 0
    columns = None
    labels = ("Name", "ID", "PID", "CPU ms/s", "User%", "Deadlines", "Wakeups",
              "GPU ms/s", "Bytes Read", "Bytes Written", "Pageins", "Packets (In/Out)",
              "Bytes (In/Out)", "Energy Impact")
    for line in text.splitlines():
        if line.lstrip().startswith("Name") and "CPU ms/s" in line:
            columns = sorted((match.start(), label) for label in labels
                             if (match := re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", line)))
            continue
        if line.lstrip().startswith("***"):
            columns = None
        if not columns:
            continue
        cells = {label: line[start:columns[index + 1][0] if index + 1 < len(columns) else len(line)].strip()
                 for index, (start, label) in enumerate(columns)}
        pid = cells.get("PID", cells.get("ID", ""))
        if not pid.isdigit() or not cells.get("Name") or int(pid) in metrics:
            continue

        def numbers(label, count=1):
            cell = cells.get(label, "")
            values = cell.replace("/", " ").split()
            if len(values) != count or any(not re.fullmatch(r"\d+(?:\.\d+)?", value) for value in values):
                return None
            parsed = [float(value) for value in values]
            return parsed if all(math.isfinite(value) for value in parsed) else None

        gpu = numbers("GPU ms/s")
        read, written = numbers("Bytes Read"), numbers("Bytes Written")
        network = numbers("Bytes (In/Out)", 2)
        def per_second(values, index=0):
            return values[index] / seconds if values is not None and seconds > 0 else None

        row = dict(name=cells["Name"], gpu_percent=gpu[0] / 10 if gpu else None,
                   io_read_rate=per_second(read), io_write_rate=per_second(written),
                   net_receive_rate=per_second(network), net_send_rate=per_second(network, 1))
        row["io_percent"] = capacity_percent(row["io_read_rate"], row["io_write_rate"], disk_capacity)
        row["net_percent"] = capacity_percent(row["net_receive_rate"], row["net_send_rate"], net_capacity, duplex=True)
        metrics[int(pid)] = row
    return metrics


def attach_task_metrics(processes, metrics):
    for process in processes:
        row = metrics.get(process.pid)
        if not row:
            continue
        name, executable = row["name"].casefold(), os.path.basename(process.command).casefold()
        if not (name.startswith(executable) or executable.startswith(name)):
            continue  # Avoid assigning a finished task's metrics to a reused PID.
        for column in ("gpu_percent", "io_percent", "net_percent", "io_read_rate", "io_write_rate",
                       "net_receive_rate", "net_send_rate"):
            setattr(process, column, row[column])


def cpu_usage(before, after):
    # Mach's 32-bit counters are ordered user, system, idle, nice.
    delta = [(new - old) & 0xFFFFFFFF for old, new in zip(before, after)]
    total = sum(delta)
    if not total:
        return dict(cpu_percent=None, cpu_user=None, cpu_system=None)
    user = (delta[0] + delta[3]) * 100 / total
    system = delta[1] * 100 / total
    return dict(cpu_percent=user + system, cpu_user=user, cpu_system=system)


class CpuMeter:
    """Public Mach host CPU counters, without subprocesses or root access."""
    def __init__(self, per_core=False):
        self.library = None
        self.per_core = per_core
        self.core_before = None
        self.task = None

    def read(self):
        if self.library is None:
            library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            library.mach_host_self.argtypes = []
            library.mach_host_self.restype = ctypes.c_uint32
            library.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                               ctypes.POINTER(ctypes.c_int32),
                                               ctypes.POINTER(ctypes.c_uint32)]
            library.host_statistics.restype = ctypes.c_int
            self.host = library.mach_host_self()
            if self.per_core:
                try:
                    self.task = ctypes.c_uint32.in_dll(library, "mach_task_self_").value
                except ValueError:
                    pass
            self.library = library
        ticks = (ctypes.c_int32 * 4)()
        count = ctypes.c_uint32(4)
        result = self.library.host_statistics(self.host, 3, ticks, ctypes.byref(count))
        if result != 0 or count.value != 4:
            raise RuntimeError(f"Mach CPU counters unavailable (status {result})")
        return tuple(value & 0xFFFFFFFF for value in ticks)

    def read_cores(self):
        if self.task is None:
            raise RuntimeError("Mach task port unavailable for per-core sampling")
        library = self.library
        library.host_processor_info.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                               ctypes.POINTER(ctypes.c_uint32),
                                               ctypes.POINTER(ctypes.POINTER(ctypes.c_int32)),
                                               ctypes.POINTER(ctypes.c_uint32)]
        library.host_processor_info.restype = ctypes.c_int
        library.vm_deallocate.argtypes = [ctypes.c_uint32, ctypes.c_size_t, ctypes.c_size_t]
        library.vm_deallocate.restype = ctypes.c_int
        cores, count = ctypes.c_uint32(), ctypes.c_uint32()
        data = ctypes.POINTER(ctypes.c_int32)()
        result = library.host_processor_info(self.host, 2, ctypes.byref(cores), ctypes.byref(data), ctypes.byref(count))
        if result != 0:
            raise RuntimeError(f"Mach per-core counters unavailable (status {result})")
        try:
            if count.value != cores.value * 4 or cores.value > 4096 or not data:
                raise RuntimeError("Invalid Mach per-core counter count")
            return [tuple(data[index * 4 + state] & 0xFFFFFFFF for state in range(4))
                    for index in range(cores.value)]
        finally:
            if data:
                library.vm_deallocate(self.task, ctypes.cast(data, ctypes.c_void_p).value, count.value * ctypes.sizeof(ctypes.c_int32))

    def start(self):
        self.before = self.read()
        self.core_before = None
        if self.per_core:
            try:
                self.core_before = self.read_cores()
            except (OSError, RuntimeError):
                pass
        self.started = time.monotonic()

    def finish(self):
        # A failed/disabled privileged sampler must still allow useful CPU deltas.
        time.sleep(max(0, .1 - (time.monotonic() - self.started)))
        values = cpu_usage(self.before, self.read())
        values["cpu_cores"] = []
        if self.core_before is not None:
            try:
                after = self.read_cores()
                if len(after) == len(self.core_before):
                    values["cpu_cores"] = [dict(core=index, **cpu_usage(before, current))
                                           for index, (before, current) in enumerate(zip(self.core_before, after))]
            except (OSError, RuntimeError):
                pass
        return values


class RusageInfoV0(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64) for name in ("user_time", "system_time", "pkg_idle_wkups",
        "interrupt_wkups", "pageins", "wired_size", "resident_size", "phys_footprint",
        "proc_start_abstime", "proc_exit_abstime")]


class FootprintReader:
    """Read the physical footprint without substituting RSS on failure."""
    def __init__(self):
        self.library = None
        self.unavailable = False

    def read(self, pid):
        if self.unavailable:
            return None
        if self.library is None:
            try:
                library = ctypes.CDLL("/usr/lib/libproc.dylib")
                library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
                library.proc_pid_rusage.restype = ctypes.c_int
                self.library = library
            except (OSError, AttributeError):
                self.unavailable = True
                return None
        usage = RusageInfoV0()
        if self.library.proc_pid_rusage(pid, 0, ctypes.byref(usage)) != 0:
            return None
        return usage.phys_footprint


def parse_disks(text):
    try:
        records = plistlib.loads(text.encode("utf-8"))
    except (ValueError, ExpatError) as error:
        raise ValueError("Invalid disk registry output") from error
    if not isinstance(records, list):
        raise ValueError("Invalid disk registry output")
    counters = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        stats = record.get("Statistics", {})
        identity = record.get("IORegistryEntryID")
        if not isinstance(stats, dict) or type(identity) is not int:
            continue
        read, written = stats.get("Bytes (Read)"), stats.get("Bytes (Write)")
        if all(type(value) is int and value >= 0 for value in (read, written)):
            counters[identity] = (read, written)
    if not counters:
        raise ValueError("No block-storage byte counters exposed by macOS")
    return counters


class DiskMeter:
    """Use per-driver counters so device changes cannot create rate spikes."""
    def __init__(self):
        self.previous = None

    rate_fields = ("disk_read_rate", "disk_write_rate")
    status_field = "disk_status"
    label = "Disk I/O"
    scope = "reporting storage driver(s) / system-wide"

    def read(self):
        counters = parse_disks(run(["/usr/sbin/ioreg", "-a", "-r", "-c", "IOBlockStorageDriver", "-d", "1"]))
        return time.monotonic(), counters

    def start(self):
        if self.previous is None:
            self.previous = self.read()

    def finish(self):
        now, current = self.read()
        before, previous = self.previous
        self.previous = now, current
        elapsed = now - before
        # New/reset devices need a baseline; removed devices contribute nothing.
        common = [identity for identity in current.keys() & previous.keys()
                  if all(new >= old for new, old in zip(current[identity], previous[identity]))]
        if elapsed <= 0 or not common:
            return {self.rate_fields[0]: None, self.rate_fields[1]: None,
                    self.status_field: f"{self.label} warming up"}
        read = sum(current[key][0] - previous[key][0] for key in common) / elapsed
        written = sum(current[key][1] - previous[key][1] for key in common) / elapsed
        return {self.rate_fields[0]: read, self.rate_fields[1]: written,
                self.status_field: f"{len(common)} {self.scope}"}


def parse_network(text, interface=""):
    lines = text.splitlines()
    header = next((line.split() for line in lines if line.split()[:1] == ["Name"]), [])
    if not all(name in header for name in ("Network", "Ibytes", "Obytes")):
        raise ValueError("Network byte columns missing from netstat")
    counters = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 4 or fields[0] == "Name":
            continue
        name = fields[0]
        if name.endswith("*") or not (name == interface if interface else re.fullmatch(r"en\d+", name)):
            continue
        link = fields[2]
        if not re.fullmatch(r"<Link#\d+>", link):
            continue  # Ignore IPv4/IPv6 address rows, which repeat counters.
        try:
            # Some link types omit Address; count numeric columns from the end.
            received = int(fields[-(len(header) - header.index("Ibytes"))])
            sent = int(fields[-(len(header) - header.index("Obytes"))])
        except (ValueError, IndexError):
            continue
        if received >= 0 and sent >= 0:
            counters[(name, link)] = (received, sent)
    if not counters:
        raise ValueError(f"No link counters for {interface or 'Ethernet/Wi-Fi (en*) interfaces'}")
    return counters


class NetworkMeter(DiskMeter):
    """Use the same counter-delta handling for network interface lifetimes."""
    rate_fields = ("network_receive_rate", "network_send_rate")
    status_field = "network_status"
    label = "Network I/O"

    def __init__(self, interface=""):
        super().__init__()
        self.interface = interface
        self.scope = f"interface(s) / {interface or 'Ethernet + Wi-Fi (en*)'}"

    def read(self):
        counters = parse_network(run(["/usr/sbin/netstat", "-ibn"]), self.interface)
        return time.monotonic(), counters


class SMCVersion(ctypes.Structure):
    _fields_ = [("major", ctypes.c_uint8), ("minor", ctypes.c_uint8),
                ("build", ctypes.c_uint8), ("reserved", ctypes.c_uint8), ("release", ctypes.c_uint16)]


class SMCLimits(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16),
                ("cpu", ctypes.c_uint32), ("gpu", ctypes.c_uint32), ("memory", ctypes.c_uint32)]


class SMCKeyInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("type", ctypes.c_uint32), ("attributes", ctypes.c_uint8)]


class SMCData(ctypes.Structure):
    # AppleSMC's 80-byte user-client message layout; only read operations are used.
    _fields_ = [("key", ctypes.c_uint32), ("version", SMCVersion), ("limits", SMCLimits),
                ("info", SMCKeyInfo), ("result", ctypes.c_uint8), ("status", ctypes.c_uint8),
                ("command", ctypes.c_uint8), ("index", ctypes.c_uint32), ("bytes", ctypes.c_uint8 * 32)]


class SystemPowerReader:
    """Best-effort, read-only AppleSMC PSTR system-power sensor (not chip sum)."""
    def __init__(self):
        self.library = None
        self.failed = False
        self.status = "System power sensor unavailable"

    def load(self):
        if ctypes.sizeof(SMCData) != 80:
            raise RuntimeError("Unexpected AppleSMC message layout")
        self.system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        self.task = ctypes.c_uint32.in_dll(self.system, "mach_task_self_").value
        library = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        signatures = {
            "IOServiceMatching": ([ctypes.c_char_p], ctypes.c_void_p),
            "IOServiceGetMatchingService": ([ctypes.c_uint32, ctypes.c_void_p], ctypes.c_uint32),
            "IOServiceOpen": ([ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                               ctypes.POINTER(ctypes.c_uint32)], ctypes.c_int),
            "IOObjectRelease": ([ctypes.c_uint32], ctypes.c_int),
            "IOServiceClose": ([ctypes.c_uint32], ctypes.c_int),
            "IOConnectCallStructMethod": ([ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
                                           ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)], ctypes.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result
        self.library = library

    def query(self, connection, request):
        response = SMCData()
        size = ctypes.c_size_t(ctypes.sizeof(response))
        result = self.library.IOConnectCallStructMethod(connection, 2, ctypes.byref(request), ctypes.sizeof(request),
                                                        ctypes.byref(response), ctypes.byref(size))
        if result or size.value != ctypes.sizeof(response) or response.result:
            raise RuntimeError("AppleSMC PSTR read unavailable")
        return response

    def read(self):
        if self.failed:
            return None
        connection = ctypes.c_uint32()
        try:
            if self.library is None:
                try:
                    self.load()
                except (OSError, AttributeError, RuntimeError, ValueError):
                    self.failed = True
                    raise
            matching = self.library.IOServiceMatching(b"AppleSMC")
            if not matching:
                raise RuntimeError("AppleSMC matching unavailable")
            service = self.library.IOServiceGetMatchingService(0, matching)
            if not service:
                raise RuntimeError("AppleSMC service unavailable")
            try:
                result = self.library.IOServiceOpen(service, self.task, 0, ctypes.byref(connection))
            finally:
                self.library.IOObjectRelease(service)
            if result or not connection.value:
                raise RuntimeError("AppleSMC access unavailable")
            request = SMCData()
            request.key = int.from_bytes(b"PSTR", "big")
            request.command = 9  # Read key metadata.
            info = self.query(connection.value, request).info
            type_code = info.type.to_bytes(4, "big")
            if (type_code, info.size) not in ((b"flt ", 4), (b"ioft", 8)):
                raise RuntimeError("Unsupported PSTR sensor format")
            request = SMCData()
            request.key = int.from_bytes(b"PSTR", "big")
            request.info.size = info.size
            request.command = 5  # Read key bytes; never send a write command.
            data = self.query(connection.value, request)
            value = decode_smc_power(type_code, bytes(data.bytes[:info.size]))
            # A running machine cannot draw zero watts; zero is a known missing-sensor sentinel.
            if value is None:
                raise RuntimeError("Invalid PSTR sensor reading")
            self.status = "AppleSMC PSTR / system DC power sensor"
            return value
        except (OSError, AttributeError, RuntimeError, TypeError, ValueError) as error:
            self.status = f"System power unavailable: {error}"
            return None
        finally:
            if connection.value:
                self.library.IOServiceClose(connection.value)


class ThermalReader:
    """Public NSProcessInfo.thermalState through the native Objective-C runtime."""
    def __init__(self):
        self.library = None
        self.failed = False

    def load(self):
        self.foundation = ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
        library = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        library.objc_getClass.argtypes = [ctypes.c_char_p]
        library.objc_getClass.restype = ctypes.c_void_p
        library.sel_registerName.argtypes = [ctypes.c_char_p]
        library.sel_registerName.restype = ctypes.c_void_p
        self.pointer = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", library))
        self.integer = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", library))
        self.void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(("objc_msgSend", library))
        self.library = library

    def read(self):
        if self.failed:
            return "unknown"
        try:
            if self.library is None:
                self.load()
            selector = self.library.sel_registerName
            pool_class = self.library.objc_getClass(b"NSAutoreleasePool")
            info_class = self.library.objc_getClass(b"NSProcessInfo")
            if not pool_class or not info_class:
                raise RuntimeError("Foundation classes unavailable")
            pool = self.pointer(self.pointer(pool_class, selector(b"alloc")), selector(b"init"))
            if not pool:
                raise RuntimeError("Foundation autorelease pool unavailable")
            try:
                info = self.pointer(info_class, selector(b"processInfo"))
                if not info:
                    raise RuntimeError("Process thermal information unavailable")
                level = self.integer(info, selector(b"thermalState"))
                return {0: "nominal", 1: "fair", 2: "serious", 3: "critical"}.get(level, "unknown")
            finally:
                self.void(pool, selector(b"drain"))
        except (OSError, AttributeError, RuntimeError, TypeError, ValueError):
            self.failed = True
            return "unknown"


class SessionStats:
    """Valid-sample means/peaks and estimated energy between power readings."""
    def __init__(self):
        self.values = {name: [0, 0.0, None] for name in ("cpu", "gpu", "memory")}
        self.previous_power = None
        self.energy = 0.0
        self.coverage = 0.0
        self.has_power = False

    def update(self, snapshot, now=None):
        now = time.monotonic() if now is None else now
        for name, value in (("cpu", snapshot.cpu_percent), ("gpu", snapshot.gpu_percent),
                            ("memory", snapshot.used if snapshot.total > 0 else None)):
            count, mean, peak = self.values[name]
            if value is not None and math.isfinite(value) and value >= 0:
                count += 1
                mean += (value - mean) / count
                peak = max(peak, value) if peak is not None else value
                self.values[name] = [count, mean, peak]
            setattr(snapshot, name + "_average", mean if count else None)
            setattr(snapshot, name + "_peak", peak)
        power = snapshot.combined_watts
        if power is not None and math.isfinite(power) and power >= 0:
            self.has_power = True
            if self.previous_power is not None:
                before, previous = self.previous_power
                elapsed = now - before
                if elapsed > 0:
                    self.energy += (previous / 2 + power / 2) * elapsed / 3600
                    self.coverage += elapsed
            self.previous_power = (now, power)
        else:
            self.previous_power = None  # Never interpolate across unavailable readings.
        snapshot.energy_wh = self.energy if self.has_power else None
        snapshot.energy_seconds = self.coverage
        return snapshot


def parse_processes(text):
    processes = []
    for line in text.splitlines():
        fields = line.strip().split(None, 4)
        if len(fields) != 5:
            continue
        try:
            processes.append(Process(int(fields[0]), float(fields[2]), int(fields[3]) * 1024, fields[4], ppid=int(fields[1])))
        except ValueError:
            continue
    return processes


class Collector:
    def __init__(self, interval, no_gpu=False, interface="", per_core=False, disk_capacity=None, net_capacity=None):
        self.disk_capacity = disk_capacity
        self.net_capacity = net_capacity
        self.interval = interval
        self.no_gpu = no_gpu
        self.previous_swap = None
        self.cpu = CpuMeter(per_core)
        self.footprints = FootprintReader()
        self.thermal = ThermalReader()
        self.system_power = SystemPowerReader()
        self.session = SessionStats()
        self.disk = DiskMeter()
        self.network = NetworkMeter(interface)
        self.task_sampling = True
        self.power_samplers = ["tasks", "cpu_power", "gpu_power"]
        self.task_flags = ["--show-process-io", "--show-process-netstats"]
        self.total = int(run(["/usr/sbin/sysctl", "-n", "hw.memsize"]).strip())
        try:
            self.chip = run(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"]).strip() or "Apple Silicon"
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            self.chip = "Apple Silicon"

    def sample_power(self):
        """Learn unsupported flags/samplers from this OS, not a chip-model table."""
        while self.power_samplers:
            command = ["/usr/bin/powermetrics", "--samplers", ",".join(self.power_samplers),
                       "-i", str(round(self.interval * 1000)), "-n", "1"]
            if self.task_sampling:
                command.extend(self.task_flags)
            if os.geteuid() != 0:
                command = ["/usr/bin/sudo", "-n"] + command
            try:
                return run(command, timeout=self.interval + 5)
            except RuntimeError as error:
                detail = str(error)
                if not re.search(r"unrecognized|unknown option|unsupported|not supported|invalid sampler|unknown sampler", detail, re.I):
                    raise
                option = re.search(r"\boption\s*[:=]?\s*['\"]?(--[\w-]+)", detail, re.I)
                rejected = option[1] if option and option[1] in self.task_flags else None
                if rejected and self.task_sampling:
                    self.task_flags.remove(rejected)
                    continue
                if re.search(r"sampler", detail, re.I):
                    named = re.search(r"\bsamplers?(?:\s+name)?\s*[:=]?\s*['\"]?([a-z][a-z0-9_]*)", detail, re.I)
                    rejected_sampler = named[1].lower() if named and named[1].lower() in self.power_samplers else None
                    if rejected_sampler:
                        self.power_samplers.remove(rejected_sampler)
                        self.task_sampling = "tasks" in self.power_samplers
                        continue
                # Older releases sometimes reject flags without naming one.
                if self.task_sampling and self.task_flags:
                    self.task_flags.clear()
                elif self.task_sampling:
                    self.power_samplers.remove("tasks")
                    self.task_sampling = False
                else:
                    raise
        raise RuntimeError("No supported powermetrics samplers available")

    def sample(self):
        snapshot = Snapshot(disk_capacity_rate=self.disk_capacity, network_capacity_rate=self.net_capacity)
        if self.net_capacity is not None:
            snapshot.network_capacity_source = "Manual full-duplex reference"
        else:
            try:
                snapshot.network_capacity_rate = parse_network_capacity(run(["/sbin/ifconfig", "-a"]))
                if snapshot.network_capacity_rate is not None:
                    snapshot.network_capacity_source = "Sum of active negotiated full-duplex Ethernet speeds"
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass  # Throughput remains usable without a capacity estimate.
        task_metrics = {}
        disk_started = False
        try:
            self.disk.start()
            disk_started = True
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            snapshot.disk_status = f"Disk I/O unavailable: {error}"
        network_started = False
        try:
            self.network.start()
            network_started = True
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            snapshot.network_status = f"Network I/O unavailable: {error}"
        cpu_started = False
        try:
            self.cpu.start()
            cpu_started = True
        except (OSError, RuntimeError) as error:
            snapshot.errors.append(f"CPU: {error}")
        if self.no_gpu:
            snapshot.gpu_status = "Disabled (--no-gpu)"
            snapshot.power_status = "Disabled (--no-gpu)"
        else:
            try:
                output = self.sample_power()
                task_metrics = parse_task_metrics(output, snapshot.disk_capacity_rate, snapshot.network_capacity_rate)
                if task_metrics:
                    snapshot.process_status = traffic_status(snapshot)
                values = {**parse_gpu(output), **parse_power(output)}
                for key, value in values.items():
                    setattr(snapshot, key, value)
                snapshot.gpu_status = ("powermetrics / system-wide" if snapshot.gpu_percent is not None
                                       else "GPU utilization unavailable in powermetrics output")
                snapshot.power_status = ("Estimated chip power / CPU + GPU + ANE"
                                         if snapshot.combined_watts is not None
                                         else "Combined power unavailable; component readings may be present")
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                hint = " (try sudo -v before launch)" if re.search(r"sudo|permission|privilege|not permitted|must be root", str(error), re.I) else ""
                snapshot.gpu_status = f"Unavailable: {error}{hint}"
                snapshot.power_status = snapshot.gpu_status
        if cpu_started:
            try:
                for key, value in self.cpu.finish().items():
                    setattr(snapshot, key, value)
            except (OSError, RuntimeError) as error:
                snapshot.errors.append(f"CPU: {error}")
        if disk_started:
            try:
                for key, value in self.disk.finish().items():
                    setattr(snapshot, key, value)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.disk.previous = None
                snapshot.disk_status = f"Disk I/O unavailable: {error}"
        if network_started:
            try:
                for key, value in self.network.finish().items():
                    setattr(snapshot, key, value)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                self.network.previous = None
                snapshot.network_status = f"Network I/O unavailable: {error}"
        try:
            values, size, pages = memory_values(run(["/usr/bin/vm_stat"]), self.total)
            for key, value in values.items():
                setattr(snapshot, key, value)
            now = time.monotonic()
            incoming, outgoing = pages.get("Swapins"), pages.get("Swapouts")
            if incoming is not None and outgoing is not None:
                if self.previous_swap:
                    before, prev_in, prev_out = self.previous_swap
                    elapsed = now - before
                    snapshot.swap_in_rate = max(0, incoming - prev_in) * size / elapsed
                    snapshot.swap_out_rate = max(0, outgoing - prev_out) * size / elapsed
                self.previous_swap = now, incoming, outgoing
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            snapshot.errors.append(f"Memory: {error}")
        try:
            snapshot.swap_used, snapshot.swap_total = parse_swap(
                run(["/usr/sbin/sysctl", "-n", "vm.swapusage"]))
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            snapshot.errors.append(f"Swap: {error}")
        try:
            level = run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
            snapshot.pressure = {"1": "normal", "2": "warning", "4": "critical"}.get(level, "unknown")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            pass  # Not exposed by every macOS version; never infer it from free RAM.
        try:
            snapshot.processes = parse_processes(run(["/bin/ps", "-axo", "pid=,ppid=,pcpu=,rss=,comm="]))
            attach_task_metrics(snapshot.processes, task_metrics)
            for process in snapshot.processes:
                process.footprint = self.footprints.read(process.pid)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            snapshot.errors.append(f"Processes: {error}")
        snapshot.system_watts = self.system_power.read()
        snapshot.system_power_status = self.system_power.status
        snapshot.thermal_state = self.thermal.read()
        snapshot.thermal_status = ("NSProcessInfo.thermalState" if snapshot.thermal_state != "unknown"
                                   else "Thermal state unavailable")
        snapshot.timestamp = time.time()
        return self.session.update(snapshot)


class DemoCollector:
    chip = "Apple Silicon / SIMULATED DATA"

    def __init__(self, per_core=False, disk_capacity=None, net_capacity=None):
        self.disk_capacity = disk_capacity
        self.net_capacity = net_capacity if net_capacity is not None else 125_000_000
        self.start = time.monotonic()
        self.per_core = per_core
        self.session = SessionStats()

    def sample(self):
        wave = (math.sin((time.monotonic() - self.start) / 5) + 1) / 2
        snapshot = Snapshot(timestamp=time.time(), total=16 * GIB, thermal_state="nominal",
                            thermal_status="SIMULATED / thermal state", used=int((10 + wave * 3) * GIB),
                        cpu_percent=25 + wave * 45, cpu_user=20 + wave * 40, cpu_system=5 + wave * 5,
                        cpu_cores=[dict(core=index, **dict(cpu_percent=20 + (index * 11 + wave * 35) % 80,
                                                         cpu_user=15 + (index * 11 + wave * 35) % 80, cpu_system=5))
                                   for index in range(8)] if self.per_core else [],
                        wired=2 * GIB, compressed=int(1.2 * GIB), cached=2 * GIB, free=GIB,
                        pressure="normal", swap_used=int(.5 * GIB), swap_total=GIB,
                        swap_in_rate=0, swap_out_rate=0, gpu_percent=50 + 45 * wave,
                        gpu_watts=3 + 5 * wave, gpu_mhz=700 + 600 * wave,
                        cpu_watts=2 + 6 * wave, ane_watts=.1,
                        combined_watts=5.1 + 11 * wave,
                        system_watts=12 + 20 * wave, system_power_status="SIMULATED / system power sensor",
                        disk_read_rate=(10 + 240 * wave) * 1024 ** 2,
                        disk_write_rate=(5 + 60 * (1 - wave)) * 1024 ** 2,
                        disk_status="SIMULATED / disk I/O",
                        network_receive_rate=(1 + 20 * wave) * 1024 ** 2,
                        network_send_rate=(.5 + 5 * (1 - wave)) * 1024 ** 2,
                        network_status="SIMULATED / network I/O",
                        power_status="SIMULATED / estimated chip power",
                        gpu_status="SIMULATED / no hardware measurements",
                        disk_capacity_rate=self.disk_capacity, network_capacity_rate=self.net_capacity,
                        network_capacity_source="SIMULATED / full-duplex reference",
                        processes=[Process(1234, 125.5, 7 * GIB, "/usr/local/bin/ollama", 65 + wave * 20, None, None, int(7.5 * GIB)),
                                   Process(2345, 46.2, 2 * GIB, "/usr/bin/python3", 5, None, None, int(2.2 * GIB)),
                                   Process(3456, 8.3, 300 * 1024 ** 2, "/System/WindowServer", 2, None, None, 350 * 1024 ** 2),
                                   Process(4567, 0, 128 * 1024 ** 2, "/bin/zsh", 0, None, None, 140 * 1024 ** 2)])
        for process, disk, incoming, outgoing in zip(snapshot.processes, (100, 25, 5, 0), (1, 15, .1, 0), (.1, 2, .2, 0)):
            process.io_read_rate, process.io_write_rate = disk * .8 * 1024 ** 2, disk * .2 * 1024 ** 2
            process.net_receive_rate, process.net_send_rate = incoming * 1024 ** 2, outgoing * 1024 ** 2
            process.io_percent = capacity_percent(process.io_read_rate, process.io_write_rate, self.disk_capacity)
            process.net_percent = capacity_percent(process.net_receive_rate, process.net_send_rate, self.net_capacity, duplex=True)
        for process, parent in zip(snapshot.processes, (1, 1234, 1, 1)):
            process.ppid = parent
        snapshot.process_status = "SIMULATED / " + traffic_status(snapshot)
        return self.session.update(snapshot)


class Sampler:
    """One worker owns collectors; the UI remains responsive during sampling."""
    def __init__(self, collector, interval):
        self.collector = collector
        self.interval = interval
        self.snapshot = None
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.work, daemon=True)

    def work(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.snapshot = self.collector.sample()
                self.error = None
            except Exception as error:
                self.collector.session.previous_power = None
                self.error = str(error)
            self.stop.wait(max(0, self.interval - (time.monotonic() - started)))


def gib(value):
    return "N/A" if value is None else f"{value / GIB:.2f} GiB"


def rate(value):
    return "N/A" if value is None else f"{value / 1024 ** 2:.1f} MiB/s"


def clean(text):
    # Process names and command errors must not inject terminal control codes.
    text = str(text)
    if text.isprintable():
        return text
    return "".join(char if char.isprintable() else "?" for char in text)


def is_active(process):
    return any(value is not None and value > 0
               for value in (process.cpu, process.gpu_percent, process.io_percent, process.net_percent,
                             process.io_read_rate, process.io_write_rate, process.net_receive_rate, process.net_send_rate))


def selected_processes(snapshot, sort, active_only, query):
    processes = [p for p in snapshot.processes
                 if (not active_only or is_active(p))
                 and (not query or query.casefold() in p.command.casefold())]
    attribute = {"memory": "rss", "footprint": "footprint", "cpu": "cpu", "io": "io_percent", "net": "net_percent"}[sort]
    def value(process):
        if sort in ("io", "net"):
            capacity = snapshot.disk_capacity_rate if sort == "io" else snapshot.network_capacity_rate
            result = process_traffic(process, sort, capacity)
        else:
            result = getattr(process, attribute)
        return result if result is not None else -1
    return sorted(processes, key=value, reverse=True)


def process_rows(snapshot, sort, active_only, query, tree=False, unicode=True):
    ordered = selected_processes(snapshot, sort, active_only, query)
    if not tree:
        return [(process, "") for process in ordered]
    by_pid = {process.pid: process for process in ordered}
    children = {}
    roots = []
    for process in ordered:
        if process.ppid in by_pid and process.ppid != process.pid:
            children.setdefault(process.ppid, []).append(process)
        else:
            roots.append(process)
    rows, visited = [], set()
    # The second pass covers malformed/cyclic ancestry without losing rows.
    for root in roots + ordered:
        stack = [(root, "", True, 0)]
        while stack:
            process, prefix, last, depth = stack.pop()
            if process.pid in visited:
                continue
            visited.add(process.pid)
            branch = ("└─ " if last else "├─ ") if unicode else ("`- " if last else "|- ")
            display = prefix + branch if depth else ""
            rows.append((process, display))
            extension = ("   " if last else "│  ") if unicode else ("   " if last else "|  ")
            next_prefix = (prefix + extension if depth else "")
            if len(next_prefix) > 24:
                next_prefix = ("… " if unicode else "..") + next_prefix[-21:]
            siblings = children.get(process.pid, [])
            for index in range(len(siblings) - 1, -1, -1):
                stack.append((siblings[index], next_prefix, index == len(siblings) - 1, depth + 1))
    return rows


def utilization_heading(value, average, peak, width, label):
    full = f"{percent(value)} {label} | Avg {percent(average)} / Peak {percent(peak)}"
    return full if len(full) <= width else f"{percent(value)} Avg{percent(average)} Peak{percent(peak)}"


def memory_heading(snapshot, width):
    def amount(value):
        return "N/A" if value is None else f"{value / GIB:.1f}G"
    stats = f"Avg {amount(snapshot.memory_average)} Peak {amount(snapshot.memory_peak)}"
    full = f"{snapshot.used / GIB:.1f} / {snapshot.total / GIB:.2f} GiB | Pressure {snapshot.pressure.upper()} | {stats}"
    compact = f"{snapshot.used / GIB:.1f}/{snapshot.total / GIB:g}G | Pressure {snapshot.pressure.upper()} | {stats}"
    for candidate in (full, compact):
        if len(candidate) <= width:
            return candidate, False
    return f"{snapshot.used / GIB:.1f}/{snapshot.total / GIB:g}G {stats}", True


def core_layout(count, width):
    """Use more core columns on wide terminals, regardless of chip generation."""
    columns = min(max(1, count), max(2, width // 16))
    return columns, width // columns, math.ceil(count / columns)


def decode_smc_power(type_code, data):
    if type_code == b"flt " and len(data) == 4:
        value = struct.unpack("<f", data)[0]
    elif type_code == b"ioft" and len(data) == 8:
        value = int.from_bytes(data, "little") / 65536
    else:
        return None
    return value if math.isfinite(value) and value > 0 else None


def power_breakdown(snapshot):
    """Partition chip estimates and an optional system-minus-chip residual."""
    def valid(value, positive=False):
        return value is not None and math.isfinite(value) and (value > 0 if positive else value >= 0)

    chip = snapshot.combined_watts if valid(snapshot.combined_watts) else None
    system = snapshot.system_watts if valid(snapshot.system_watts, positive=True) else None
    readings = [value if valid(value) else None for value in
                (snapshot.cpu_watts, snapshot.gpu_watts, snapshot.ane_watts)]
    # Account for rounding/model differences using the explicitly reported chip
    # budget. Never subtract both chip and component totals from system power.
    if chip is not None and all(value is not None for value in readings):
        component_sum = sum(readings)
        if component_sum > 0:
            readings = [value * chip / component_sum for value in readings]
        elif chip != 0:
            readings = [None, None, None]  # The chip total cannot be attributed.
    parts = [(name, value, color) for name, value, color in zip(
        ("cpu_power", "gpu_power", "ane_power"), readings, (2, 1, 5))]
    other = system - chip if system is not None and chip is not None and system >= chip else None
    if other is not None:
        parts.append(("other_power", other, 6))
    return dict(parts=parts, other=other, scope="system" if other is not None else "chip",
                total=system if other is not None else chip)


def system_power_fragments(snapshot, width):
    if snapshot.system_watts is None:
        return [("Total system power N/A", 0)]
    fragments = [(f"Total system power {watts(snapshot.system_watts)}", 0)]
    if sum(len(text) for text, color in fragments) > width:
        fragments = [(f"System {watts(snapshot.system_watts).replace(' ', '')}", 0)]
    return fragments


def component_power_fragments(snapshot, width, other=None):
    readings = (snapshot.cpu_watts, snapshot.gpu_watts, snapshot.ane_watts)
    colors = (2, 1, 5)
    if other is not None:
        readings += (other,)
        colors += (6,)
    styles = (("CPU ", "  GPU ", "  Neural Engine ", False),
              ("CPU ", " GPU ", " Neural Engine ", True),
              ("CPU ", " GPU ", " ANE ", True),
              ("CPU", " GPU", " ANE", True))
    for first, second, third, compact in styles:
        labels = (first, second, third, " Other" if first == "CPU" else " Other ")
        fragments = [(label + (watts(value).replace(" ", "") if compact else watts(value)), color)
                     for label, value, color in zip(labels, readings, colors)]
        if sum(len(text) for text, color in fragments) <= width:
            return fragments
    if other is not None:
        # Share the watt unit and reduce precision only in narrow panels.
        for precision in (1, 0):
            fragments = [(label + ("N/A" if value is None else f"{value:.{precision}f}"), color)
                         for label, value, color in zip(("CPU", " GPU", " ANE", " Other"), readings, colors)]
            fragments[-1] = (fragments[-1][0] + "W", 6)
            if sum(len(text) for text, color in fragments) <= width:
                return fragments
    return fragments


def power_heading(snapshot, peak, width, system_peak=None):
    total = watts(snapshot.combined_watts)
    maximum = watts(peak).replace(" ", "")
    system_maximum = watts(system_peak).replace(" ", "")
    peaks = f"[Chip Peak {maximum}] [Peak {system_maximum}]"
    candidates = [f"{total} {peaks}", f"{total.replace(' ', '')} {peaks}", peaks]
    for precision in (1, 0):
        chip = "N/A" if peak is None else f"{peak:.{precision}f}W"
        system = "N/A" if system_peak is None else f"{system_peak:.{precision}f}W"
        candidates.append(f"[Chip Peak {chip}] [Peak {system}]")
    return next((value for value in candidates if len(value) <= width), candidates[-1])


def bar(value, width=30):
    if value is None:
        return "[" + "?" * width + "] N/A"
    filled = round(max(0, min(100, value)) * width / 100)
    return "[" + "#" * filled + "-" * (width - filled) + f"] {value:5.1f}%"


def watts(value):
    return "N/A" if value is None else f"{value:.2f} W"


def percent(value):
    return "N/A" if value is None else f"{value:.1f}%"


def sparkline(values, width, ceiling=100, unicode=True):
    levels = "▁▂▃▄▅▆▇█" if unicode else " .:-=+*#%@"
    return "".join("?" if value is None else levels[round(max(0, min(1, value / max(ceiling, .001))) * (len(levels) - 1))]
                   for value in list(values)[-width:])


def fit_history(values, width, window=60):
    """Fit a fixed sample window to terminal cells, keeping peaks when narrow."""
    if width <= 0:
        return []
    samples = list(values)[-window:]
    samples = [None] * (window - len(samples)) + samples
    fitted = []
    for index in range(width):
        start = index * window // width
        end = max(start + 1, (index + 1) * window // width)
        known = [value for value in samples[start:end] if value is not None]
        fitted.append(max(known) if known else None)
    return fitted


def power_ceiling(values, maximum=None):
    """Use an explicit known limit, or recent measured power with headroom."""
    if maximum is not None:
        return maximum
    peak = max((value for value in values if value is not None and math.isfinite(value) and value >= 0), default=0)
    required = max(10, peak * 1.25)
    step = 5 if required < 100 else 10 ** max(1, math.floor(math.log10(required)) - 1)
    return math.ceil(required / step) * step


def memory_details(snapshot, width):
    full = (f"Wired {gib(snapshot.wired)} / Cache {gib(snapshot.cached)} / "
            f"Compressed {gib(snapshot.compressed)}")
    if len(full) <= width:
        return [full]
    compact = (f"Wired{snapshot.wired / GIB:.2f}G Cache{snapshot.cached / GIB:.2f}G "
               f"Comp{snapshot.compressed / GIB:.2f}G")
    return textwrap.wrap(compact, width=width, break_long_words=False, break_on_hyphens=False)


def swap_layout(snapshot, width):
    """Reserve text before scaling swap capacity against RAM on every redraw."""
    def size(value):
        return "N/A" if value is None else f"{value / GIB:.2f}".rstrip("0").rstrip(".")

    usage = (snapshot.swap_used / snapshot.swap_total * 100 if snapshot.swap_total and snapshot.swap_used is not None else
             0 if snapshot.swap_total == 0 and snapshot.swap_used == 0 else None)
    amount = ("N/A" if snapshot.swap_used is None and snapshot.swap_total is None else
              f"{size(snapshot.swap_used)}/{size(snapshot.swap_total)}G")
    suffix = f" {percent(usage):>6}"
    incoming = "N/A" if snapshot.swap_in_rate is None else f"{snapshot.swap_in_rate / 1024 ** 2:.1f}"
    outgoing = "N/A" if snapshot.swap_out_rate is None else f"{snapshot.swap_out_rate / 1024 ** 2:.1f}"
    details = f"Swap {amount} | In {incoming}M/s Out {outgoing}M/s"
    if len(details) > width:
        details = f"Swap {amount} In{incoming}M/s Out{outgoing}M/s"
    below = textwrap.wrap(details, width=width, break_long_words=False, break_on_hyphens=False)
    maximum = max(0, width - 7 - len(suffix))
    graph_width = maximum
    if snapshot.swap_total is not None and snapshot.total > 0:
        graph_width = round(maximum * min(1, max(0, snapshot.swap_total / snapshot.total)))
    return graph_width, usage, suffix, below


def load_color(value):
    if value is None:
        return 7
    return 2 if value < 35 else 3 if value < 65 else 6 if value < 85 else 4


def gpu_color(value):
    return 7 if value is None else 2 if value < 65 else 4


def meter_cells(parts, width, total=100):
    """Allocate stacked categories by cumulative rounding, with no overflow."""
    if total is None or total <= 0 or any(value is None for value, _ in parts):
        return [7] * width, False
    cells = []
    cumulative = 0
    for value, color in parts:
        cumulative += max(0, value)
        target = round(min(1, cumulative / total) * width)
        cells.extend([color] * max(0, target - len(cells)))
    return cells + [7] * (width - len(cells)), True


def screen(stdscr, sampler, args):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.timeout(100)
    has_colors = curses.has_colors()
    if has_colors:
        curses.start_color()
        background = curses.COLOR_BLACK
        try:
            curses.use_default_colors()
            background = -1
        except curses.error:
            pass
        # Violet, sage, gold, coral, rose, amber, gray, ivory. No cyan,
        # including on terminals limited to the basic eight-color palette.
        palette = (141, 114, 221, 203, 175, 215, 244, 230) if curses.COLORS >= 256 else (
            curses.COLOR_MAGENTA, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED,
            curses.COLOR_BLUE, curses.COLOR_YELLOW, curses.COLOR_WHITE, curses.COLOR_WHITE)
        for index, color in enumerate(palette, 1):
            curses.init_pair(index, color, background)
    unicode = True
    try:
        "╭─╮│╰╯▁█".encode(sys.stdout.encoding or "ascii")
    except UnicodeEncodeError:
        unicode = False
    history = {name: deque(maxlen=60) for name in ("cpu", "gpu", "ram", "power", "read", "write", "receive", "send", "system_power")}
    last_timestamp = None
    sort, active_only = args.sort, args.active_only
    show_per_core = args.per_core
    show_tree = args.tree
    show_thermal = not args.no_thermal
    offset = 0
    rows_snapshot, rows_key, cached_rows = None, None, []
    first_process_row = 26
    while True:
        height, width = stdscr.getmaxyx()
        stdscr.erase()

        def put(row, text, color=0, bold=False, col=0, limit=None, dim=False):
            if row < 0 or row >= height or col >= width - 1:
                return
            attr = (curses.color_pair(color) if has_colors else 0) | (curses.A_BOLD if bold else 0)
            if dim:
                attr |= curses.A_DIM
            try:
                stdscr.addnstr(row, col, clean(text), max(0, min(width - col - 1, limit if limit is not None else width)), attr)
            except curses.error:
                pass

        def panel(row, col, size, title, color, panel_height=7):
            tl, tr, bl, br, horizontal, vertical = ("╭", "╮", "╰", "╯", "─", "│") if unicode else ("+", "+", "+", "+", "-", "|")
            put(row, tl + horizontal * (size - 2) + tr, 1, col=col)
            put(row, f" {title} ", 1, True, col + 2, size - 4)
            for y in range(row + 1, row + panel_height - 1):
                put(y, vertical, 1, col=col)
                put(y, vertical, 1, col=col + size - 1)
            put(row + panel_height - 1, bl + horizontal * (size - 2) + br, 1, col=col)

            def content(line, text, bold=False, tint=None):
                put(row + line, text, color if tint is None else tint, bold, col + 2, size - 4)
            return content

        def colored_text(row, col, fragments, size):
            origin = col
            for text, color in fragments:
                remaining = size - (col - origin)
                if remaining <= 0:
                    break
                put(row, text, color, col=col, limit=remaining)
                col += len(text)

        def draw_cells(row, col, cells):
            """Send adjacent cells with identical attributes in one curses call."""
            glyphs, style = [], None
            for glyph, color, bold, dim in cells:
                next_style = (color, bold, dim)
                if glyphs and next_style != style:
                    put(row, "".join(glyphs), style[0], style[1], col=col, dim=style[2])
                    col += len(glyphs)
                    glyphs = []
                glyphs.append(glyph)
                style = next_style
            if glyphs:
                put(row, "".join(glyphs), style[0], style[1], col=col, dim=style[2])

        def meter(row, col, size, parts, value, total=100, gradient=None, suffix=None):
            cells, known = meter_cells(parts, size, total)
            put(row, "[", 7, col=col)
            drawing = []
            for index, color in enumerate(cells):
                filled = known and color != 7
                if filled and gradient:
                    color = gradient((index + .5) / size * 100)
                glyph = ("█" if unicode else "|") if filled else ("░" if unicode else ".")
                drawing.append((glyph if known else "?", color, filled, not filled))
            draw_cells(row, col + 1, drawing)
            put(row, "]", 7, col=col + size + 1)
            put(row, suffix if suffix is not None else f" {percent(value):>6}", 8,
                True, col=col + size + 2)

        def trend(row, col, name, size, ceiling=100, label="Histogram ", tint=None, fill=False):
            put(row, label, 7, col=col)
            plot_width = max(1, size - len(label))
            values = fit_history(history[name], plot_width) if fill else list(history[name])[-plot_width:]
            drawing = []
            for index, value in enumerate(values):
                glyph = ("·" if unicode else ".") if fill and value is None else sparkline([value], 1, ceiling, unicode)
                color = (tint if value is not None and tint is not None else
                         (gpu_color if name == "gpu" else load_color)(
                             None if value is None else value / max(ceiling, .001) * 100))
                drawing.append((glyph, color, value is not None, value is None))
            draw_cells(row, col + len(label), drawing)

        put(0, f" METALTOP  /  {sampler.collector.chip}", 1, True)
        snapshot = sampler.snapshot
        if snapshot is None:
            put(2, "Collecting first sample..." if not sampler.error else f"Sampling error: {sampler.error}")
        elif height < 24 or width < 76:
            put(2, "Resize terminal to at least 76 columns x 24 rows. q: quit")
        else:
            used_percent = snapshot.used / snapshot.total * 100 if snapshot.total else None
            breakdown = power_breakdown(snapshot)
            if snapshot.timestamp != last_timestamp:
                for name, value in (("cpu", snapshot.cpu_percent), ("gpu", snapshot.gpu_percent),
                                    ("ram", used_percent), ("power", snapshot.combined_watts),
                                    ("read", snapshot.disk_read_rate), ("write", snapshot.disk_write_rate),
                                    ("receive", snapshot.network_receive_rate), ("send", snapshot.network_send_rate)):
                    history[name].append(value)
                history["system_power"].append(snapshot.system_watts)
                last_timestamp = snapshot.timestamp
            age = time.time() - snapshot.timestamp
            stale = age > max(5, args.interval * 3)
            stamp = datetime.datetime.fromtimestamp(snapshot.timestamp).strftime("%H:%M:%S")
            put(1, f" {stamp}  /  refresh {args.interval:g}s  /  sample age {age:.1f}s{'  STALE' if stale else ''}", 3 if stale else 0)
            thermal_color = {"nominal": 2, "fair": 3, "serious": 6, "critical": 4}.get(snapshot.thermal_state, 7)
            if show_thermal:
                put(2, f" Thermal {snapshot.thermal_state.upper() if snapshot.thermal_state != 'unknown' else 'N/A'}", thermal_color)
            left = (width - 3) // 2
            right = width - 3 - left
            pressure_color = {"normal": 2, "warning": 3, "critical": 4}.get(snapshot.pressure, 3)

            core_columns, cell_width, available_core_rows = core_layout(len(snapshot.cpu_cores), left - 4)
            core_rows = available_core_rows if show_per_core else 0
            cpu_height = max(6, 4 + core_rows)
            ram_top = 3 + cpu_height
            details = memory_details(snapshot, left - 4)
            swap_width, swap_percent, swap_suffix, swap_below = swap_layout(snapshot, left - 4)
            swap_row = ram_top + 3 + len(details)
            ram_height = max(7, 5 + len(details) + len(swap_below))
            io_top = ram_top + ram_height
            if height < io_top + 5:
                put(2, f"Resize terminal to at least {io_top + 5} rows. 1: total CPU view")
                stdscr.refresh()
                key = stdscr.getch()
                if key in (ord("q"), ord("Q"), 27):
                    return
                if key == ord("1"):
                    show_per_core = not show_per_core
                continue

            cpu = panel(3, 0, left, "CPU / PER CORE" if show_per_core else "CPU", 2, panel_height=cpu_height)
            cpu(1, utilization_heading(snapshot.cpu_percent, snapshot.cpu_average, snapshot.cpu_peak, left - 4, "BUSY"), True)
            meter(5, 2, left - 14, [(snapshot.cpu_user, 2), (snapshot.cpu_system, 4)], snapshot.cpu_percent)
            if show_per_core and snapshot.cpu_cores:
                label_size = max(3, len(str(len(snapshot.cpu_cores) - 1)) + 1)
                for index, core in enumerate(snapshot.cpu_cores):
                    row, col = 6 + index // core_columns, 2 + (index % core_columns) * cell_width
                    put(row, f"{core['core']:02d} ", 7, col=col)
                    cells, known = meter_cells([(core["cpu_user"], 2), (core["cpu_system"], 4)], max(1, cell_width - label_size - 5))
                    drawing = []
                    for color in cells:
                        glyph = ("█" if unicode else "|") if color != 7 else ("░" if unicode else ".")
                        drawing.append((glyph if known else "?", color, False, color == 7))
                    draw_cells(row, col + label_size, drawing)
                    value = "N/A" if core["cpu_percent"] is None else f"{core['cpu_percent']:.0f}%"
                    put(row, f"{value:>4} ", 8, col=col + cell_width - 5)
            else:
                cpu_details = [(f"User {percent(snapshot.cpu_user)}", 2),
                               (f"  System {percent(snapshot.cpu_system)}", 4)]
                details_width = sum(len(text) for text, color in cpu_details)
                colored_text(6, 2 + max(0, (left - 4 - details_width) // 2), cpu_details, left - 4)
                if show_per_core:
                    cpu(4, "Per-core counters unavailable", tint=3)
                else:
                    trend(7, 2, "cpu", left - 4, fill=True)

            gpu = panel(3, left + 2, right, "GPU", 1, panel_height=6)
            gpu(1, utilization_heading(snapshot.gpu_percent, snapshot.gpu_average, snapshot.gpu_peak, right - 4, "ACTIVE"), True, tint=2)
            meter(5, left + 4, right - 14, [(snapshot.gpu_percent, 2)], snapshot.gpu_percent, gradient=gpu_color)
            frequency = "N/A" if snapshot.gpu_mhz is None else f"{snapshot.gpu_mhz:.0f} MHz"
            frequency_text = f"Frequency {frequency}"
            put(6, frequency_text, col=left + 4 + max(0, (right - 4 - len(frequency_text)) // 2), limit=right - 4)
            trend(7, left + 4, "gpu", right - 4, fill=True)

            heading, pressure_in_title = memory_heading(snapshot, left - 4)
            ram_title = "RAM / UNIFIED" + (f" | Pressure {snapshot.pressure.upper()}" if pressure_in_title else "")
            if len(ram_title) > left - 6:
                ram_title = ram_title.replace(" | ", "|")
            if len(ram_title) > left - 6:
                ram_title = f"RAM | Pressure {snapshot.pressure.upper()}"
            ram = panel(ram_top, 0, left, ram_title, pressure_color, panel_height=ram_height)
            ram(1, heading, True)
            apps = max(0, snapshot.used - snapshot.wired - snapshot.compressed)
            meter(ram_top + 2, 2, left - 14, [(apps, 2), (snapshot.wired, 3), (snapshot.compressed, 5)],
                  used_percent, total=snapshot.total)
            for index, line in enumerate(details, 3):
                ram(index, line, tint=0)
            # Capacity controls length relative to RAM; usage controls fill.
            put(swap_row, "Swap", 5, col=2)
            meter(swap_row, 7, swap_width, [(snapshot.swap_used, 5)], swap_percent,
                  total=snapshot.swap_total, suffix=swap_suffix)
            for index, line in enumerate(swap_below, swap_row - ram_top + 1):
                ram(index, line, tint=0)

            parts = breakdown["parts"]
            bar_total = sum(value for name, value, color in parts) if all(value is not None for name, value, color in parts) else None
            ceiling = power_ceiling(list(history["power"]) + list(history["system_power"]) + [bar_total], args.max_power)
            scale_mode = "fixed" if args.max_power is not None else "auto"
            power_title = f"POWER / BREAKDOWN | {ceiling:g}W {scale_mode}"
            if len(power_title) > right - 6:
                power_title = f"POWER {ceiling:g}W {scale_mode}"
            power = panel(ram_top, left + 2, right, power_title, 5, panel_height=ram_height)
            observed_peak = max((value for value in history["power"] if value is not None), default=None)
            system_peak = max((value for value in history["system_power"] if value is not None), default=None)
            headline = power_heading(snapshot, observed_peak, right - 4, system_peak)
            chip_heading, separator, system_heading = headline.partition(" [Peak ")
            power(1, chip_heading, True, tint=2)
            put(ram_top + 1, separator + system_heading, 0, True,
                col=left + 4 + len(chip_heading), limit=right - 4 - len(chip_heading))
            colored_text(ram_top + 2, left + 4, component_power_fragments(snapshot, right - 4, breakdown["other"]), right - 4)
            colored_text(ram_top + 3, left + 4, system_power_fragments(snapshot, right - 4), right - 4)
            components = [(value, color) for name, value, color in breakdown["parts"]]
            meter(ram_top + 4, left + 4, right - 14, components, None, total=ceiling,
                  suffix=" " + breakdown["scope"])
            history_width = (right - 5) // 2
            for col, size, name, label, tint, value in (
                    (left + 4, history_width, "power", "Chip ", 1, snapshot.combined_watts),
                    (left + 5 + history_width, right - 5 - history_width,
                     "system_power", "Total ", 6, snapshot.system_watts)):
                trend(ram_top + 5, col, name, size, ceiling, label, tint=tint, fill=True)
                if value is None:
                    put(ram_top + 5, "N/A", 7, col=col + size - 3)

            # Keep sampler failures visible without replacing the memory status.
            if snapshot.gpu_percent is None or snapshot.combined_watts is None:
                message = snapshot.power_status if snapshot.combined_watts is None else snapshot.gpu_status
                thermal = f"Thermal {snapshot.thermal_state.upper()} | " if show_thermal else ""
                put(2, " " + thermal + message, 3)

            first_process_row = io_top + 8
            expanded = height >= first_process_row + 4

            def io_panel(col, size, title, incoming, outgoing, first_label, second_label, status):
                ceiling = max(1024 ** 2, max((value for name in (incoming, outgoing) for value in history[name]
                                             if value is not None), default=0))
                panel(io_top, col, size, f"{title} {ceiling / 1024 ** 2:.1f} MiB/s", 1,
                      panel_height=5 if expanded else 4)
                first, second = history[incoming][-1], history[outgoing][-1]
                if first is None or second is None:
                    put(io_top + 1, status, 3, col=col + 2, limit=size - 4)
                else:
                    colored_text(io_top + 1, col + 2, [(f"{first_label} {first / 1024 ** 2:.1f}", 2),
                                                         (f" / {second_label} {second / 1024 ** 2:.1f}", 4)], size - 4)
                if expanded:
                    label_width = max(len(first_label), len(second_label))
                    trend(io_top + 2, col + 2, incoming, size - 4, ceiling, f"{first_label:<{label_width}} ", tint=2, fill=True)
                    trend(io_top + 3, col + 2, outgoing, size - 4, ceiling, f"{second_label:<{label_width}} ", tint=4, fill=True)
                else:
                    half = (size - 4) // 2
                    trend(io_top + 2, col + 2, incoming, half, ceiling, first_label[0] + " ", tint=2, fill=True)
                    trend(io_top + 2, col + 2 + half, outgoing, size - 4 - half, ceiling, second_label[0] + " ", tint=4, fill=True)

            io_panel(0, left, "DISK I/O", "read", "write", "Read", "Write", snapshot.disk_status)
            io_panel(left + 2, right, "NET I/O", "receive", "send", "Recv", "Send", snapshot.network_status)
            if expanded:
                put(first_process_row - 2, f" PROCESSES  /  {sort}  /  {'active' if active_only else 'all'}  /  {'tree' if show_tree else 'flat'}  /  {args.filter or 'no filter'}", 1, True)
                io_label, net_label = traffic_labels(snapshot)
                put(first_process_row - 1, f"{'PID':>9} {'CPU%':>6} {io_label:>6} {net_label:>6} {'RSS GiB':>8} {'Foot GiB':>8}  COMMAND", 0, True)
            current_rows_key = (snapshot.timestamp, sort, active_only, args.filter, show_tree, unicode)
            if rows_snapshot is not snapshot or rows_key != current_rows_key:
                cached_rows = process_rows(snapshot, sort, active_only, args.filter, show_tree, unicode)
                rows_snapshot, rows_key = snapshot, current_rows_key
            rows = cached_rows
            count = max(0, height - first_process_row - 3) if expanded else 0
            offset = min(offset, max(0, len(rows) - count))
            for index, (process, prefix) in enumerate(rows[offset:offset + count], first_process_row):
                marker = "*" if is_active(process) else " "
                put(index, f" {marker}{process.pid:7d}", 7)
                put(index, f"{process.cpu:6.1f}", load_color(process.cpu), col=10)
                for col, value in ((17, process_traffic(process, "io", snapshot.disk_capacity_rate)),
                                   (24, process_traffic(process, "net", snapshot.network_capacity_rate))):
                    capacity = snapshot.disk_capacity_rate if col == 17 else snapshot.network_capacity_rate
                    color = load_color(value) if capacity is not None else 2
                    put(index, f"{'N/A' if value is None else f'{value:.1f}':>6}", color, col=col)
                put(index, f"{process.rss / GIB:8.2f}", 1, col=31)
                footprint = "N/A" if process.footprint is None else f"{process.footprint / GIB:.2f}"
                put(index, f"{footprint:>8}", 5, col=40)
                put(index, prefix + process.command, 8 if marker == "*" else 0, col=50)
            if not rows and expanded:
                put(first_process_row, " No matching processes")
            notice = "; ".join(snapshot.errors) or sampler.error or snapshot.process_status
            if expanded:
                put(height - 3, f" {notice}", 3 if snapshot.errors or sampler.error else 0)
                put(height - 2, " Other = system - chip (when available); Chip Peak = chip, Peak = total system.")
            elif height - 2 > io_top + 3:
                put(height - 2, f" {notice}" if snapshot.errors or sampler.error else
                    f" Enlarge to {first_process_row + 4} rows for processes. Power shows chip estimates.",
                    3 if snapshot.errors or sampler.error else 7)
        put(height - 1, " q quit | 1 CPU cores | t tree h heat | m/f/c/i/n sort | a active | arrows", 1)
        stdscr.refresh()
        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            return
        if key in (ord("m"), ord("f"), ord("c"), ord("i"), ord("n")):
            sort, offset = {ord("m"): "memory", ord("f"): "footprint", ord("c"): "cpu", ord("i"): "io", ord("n"): "net"}[key], 0
        elif key == ord("1"):
            show_per_core, offset = not show_per_core, 0
        elif key == ord("t"):
            show_tree, offset = not show_tree, 0
        elif key == ord("h"):
            show_thermal = not show_thermal
        elif key == ord("a"):
            active_only, offset = not active_only, 0
        elif key in (curses.KEY_DOWN, curses.KEY_NPAGE):
            offset += 1 if key == curses.KEY_DOWN else max(1, height - first_process_row - 3)
        elif key in (curses.KEY_UP, curses.KEY_PPAGE):
            offset = max(0, offset - (1 if key == curses.KEY_UP else max(1, height - first_process_row - 3)))


def print_snapshot(snapshot, args):
    if args.json:
        record = asdict(snapshot)
        record["processes"] = [dict(asdict(process), tree_prefix=prefix) for process, prefix in
                               process_rows(snapshot, args.sort, args.active_only, args.filter, args.tree)]
        record["other_watts"] = power_breakdown(snapshot)["other"]
        record["simulated"] = args.demo
        print(json.dumps(record), flush=True)
        return
    print(f"{'SIMULATED | ' if args.demo else ''}RAM {gib(snapshot.used)} / {gib(snapshot.total)} | pressure {snapshot.pressure}")
    if not args.no_thermal:
        print(f"Thermal {snapshot.thermal_state.upper()}")
    print(f"CPU {percent(snapshot.cpu_percent)} | user {percent(snapshot.cpu_user)} | system {percent(snapshot.cpu_system)}")
    print(f"Compressed {gib(snapshot.compressed)} | swap {gib(snapshot.swap_used)} | swap in {rate(snapshot.swap_in_rate)} out {rate(snapshot.swap_out_rate)}")
    print(f"GPU {bar(snapshot.gpu_percent)} | {snapshot.gpu_status}")
    power = "N/A" if snapshot.gpu_watts is None else f"{snapshot.gpu_watts:.2f} W"
    frequency = "N/A" if snapshot.gpu_mhz is None else f"{snapshot.gpu_mhz:.0f} MHz"
    print(f"GPU power {power} | active frequency {frequency}")
    print(f"Chip power {watts(snapshot.combined_watts)} | CPU {watts(snapshot.cpu_watts)} | GPU {watts(snapshot.gpu_watts)} | ANE {watts(snapshot.ane_watts)}")
    print(f"Total system power {watts(snapshot.system_watts)}")
    if snapshot.system_watts is not None:
        print(f"Other system power {watts(power_breakdown(snapshot)['other'])}")
    print(f"Session CPU Avg {percent(snapshot.cpu_average)} / Peak {percent(snapshot.cpu_peak)} | "
          f"GPU Avg {percent(snapshot.gpu_average)} / Peak {percent(snapshot.gpu_peak)}")
    print(f"Session memory Avg {gib(snapshot.memory_average)} / Peak {gib(snapshot.memory_peak)} | "
          f"chip energy {'N/A' if snapshot.energy_wh is None else f'{snapshot.energy_wh:.3f} Wh'}")
    print(clean(snapshot.power_status))
    print(f"Disk I/O read {rate(snapshot.disk_read_rate)} | write {rate(snapshot.disk_write_rate)}")
    print(clean(snapshot.disk_status))
    print(f"Network receive {rate(snapshot.network_receive_rate)} | send {rate(snapshot.network_send_rate)}")
    print(clean(snapshot.network_status))
    if args.per_core:
        for core in snapshot.cpu_cores:
            print(f"CPU {core['core']:02d} {bar(core['cpu_percent'])}")
    io_label, net_label = traffic_labels(snapshot)
    print(f"    PID    CPU% {io_label:>6} {net_label:>6}   RSS GiB  Foot GiB  COMMAND (* active)")
    for process, prefix in process_rows(snapshot, args.sort, args.active_only, args.filter, args.tree)[:args.limit]:
        marker = "*" if is_active(process) else " "
        columns = " ".join(f"{'N/A' if value is None else f'{value:.1f}':>6}"
                           for value in (process_traffic(process, "io", snapshot.disk_capacity_rate),
                                         process_traffic(process, "net", snapshot.network_capacity_rate)))
        footprint = "N/A" if process.footprint is None else f"{process.footprint / GIB:.2f}"
        print(clean(f"{marker}{process.pid:7d} {process.cpu:7.1f} {columns} {process.rss / GIB:9.2f} {footprint:>9}  {prefix}{process.command}"))
    print(clean(snapshot.process_status))
    for error in snapshot.errors:
        print(clean(f"Warning: {error}"))


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=float, default=1, help="sample interval in seconds (0.5 to 60)")
    parser.add_argument("--max-power", type=float, default=None,
                        help="fixed power graph range in watts; otherwise auto-scale the displayed breakdown")
    parser.add_argument("--disk-capacity-mibs", type=float, default=None,
                        help="measured combined disk throughput reference in MiB/s for process IO%%")
    parser.add_argument("--net-capacity-mbps", type=float, default=None,
                        help="full-duplex network capacity reference in Mbps for process Net%%; otherwise detect Ethernet")
    parser.add_argument("--no-gpu", action="store_true", help="skip privileged GPU, power, and per-process traffic sampling")
    parser.add_argument("--active-only", action="store_true", help="show processes with nonzero reported CPU/GPU/I/O/network activity")
    parser.add_argument("--tree", action="store_true", help="start with the process tree (t toggles)")
    parser.add_argument("--no-thermal", action="store_true", help="hide thermal status in the interface (h toggles)")
    parser.add_argument("--per-core", action="store_true", help="show individual CPU core meters")
    parser.add_argument("--filter", default="", help="case-insensitive substring of executable path")
    parser.add_argument("--interface", default="", help="network interface to monitor (default: all en* Ethernet/Wi-Fi)")
    parser.add_argument("--sort", choices=("memory", "footprint", "cpu", "io", "net"), default="memory")
    parser.add_argument("--once", action="store_true", help="print one snapshot and exit")
    parser.add_argument("--json", action="store_true", help="emit newline-delimited JSON instead of the TUI")
    parser.add_argument("--limit", type=int, default=15, help="process rows in --once text mode")
    parser.add_argument("--demo", action="store_true", help="simulate data on any platform; no macOS commands")
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or not .5 <= args.interval <= 60:
        parser.error("--interval must be between 0.5 and 60 seconds")
    if args.limit < 1:
        parser.error("--limit must be positive")
    if args.max_power is not None and (not math.isfinite(args.max_power) or args.max_power <= 0):
        parser.error("--max-power must be a positive finite watt value")
    for option in ("disk_capacity_mibs", "net_capacity_mbps"):
        value = getattr(args, option)
        multiplier = 1024 ** 2 if option == "disk_capacity_mibs" else 1e6 / 8
        if value is not None and (not math.isfinite(value * multiplier) or value <= 0):
            parser.error(f"--{option.replace('_', '-')} must be a positive finite value")
    return args


def main(argv=None):
    args = arguments(argv)
    if not args.demo and (sys.platform != "darwin" or platform.machine() != "arm64"):
        print("Live monitoring requires Apple Silicon macOS and native arm64 Python. Use --demo to preview.", file=sys.stderr)
        return 2
    if not (args.once or args.json) and not (sys.stdout.isatty() and sys.stdin.isatty()):
        print("Interactive mode needs a terminal. Use --once or --json.", file=sys.stderr)
        return 2
    try:
        disk_capacity = args.disk_capacity_mibs * 1024 ** 2 if args.disk_capacity_mibs is not None else None
        net_capacity = args.net_capacity_mbps * (1e6 / 8) if args.net_capacity_mbps is not None else None
        # Collect both CPU views in interactive mode so toggling never mutates
        # collector state from the UI thread or waits for a new baseline.
        collect_cores = args.per_core or not (args.once or args.json)
        collector = (DemoCollector(collect_cores, disk_capacity, net_capacity) if args.demo else
                     Collector(args.interval, args.no_gpu, args.interface, collect_cores, disk_capacity, net_capacity))
        if args.once or args.json:
            while True:
                started = time.monotonic()
                print_snapshot(collector.sample(), args)
                if args.once:
                    return 0
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
        sampler = Sampler(collector, args.interval)
        sampler.thread.start()
        try:
            curses.wrapper(screen, sampler, args)
        finally:
            sampler.stop.set()
            # Finite powermetrics sampling finishes naturally, including on quit.
            sampler.thread.join(timeout=args.interval + 25)
        return 0
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired, curses.error) as error:
        print(clean(f"metaltop: {error}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
