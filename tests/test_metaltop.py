import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import metaltop as app


# Representative command output, deliberately using 16 KiB pages (M2).
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                 100.
Pages active:                               300.
Pages inactive:                             200.
Pages speculative:                           20.
Pages wired down:                           150.
Pages purgeable:                             10.
File-backed pages:                          120.
Anonymous pages:                            400.
Pages stored in compressor:                1000.
Pages occupied by compressor:                80.
Swapins:                                     12.
Swapouts:                                    34.
"""

GPU = """*** Sampled system activity (Sat Dec 26 10:00:00 2026 +0200) (1000.00ms elapsed) ***
GPU HW active frequency: 1128 MHz
GPU HW active residency:  81.25% (396 MHz: 0% 1128 MHz: 81%)
GPU SW requested state: (P1 : 100%)
GPU Power: 4567 mW
"""

POWER = """CPU Power: 2500 mW
ANE Power: 125 mW
Combined Power (CPU + GPU + ANE): 7192 mW
"""


def task_output(rows, pid_label="ID", include_gpu=True):
    columns = [("Name", 36), (pid_label, 7), ("CPU ms/s", 12), ("User%", 8),
               ("Deadlines (<2 ms, 2-5 ms)", 27), ("Wakeups (Intr, Pkg idle)", 27)]
    if include_gpu:
        columns.append(("GPU ms/s", 12))
    columns += [("Bytes Read", 14), ("Bytes Written", 15), ("Pageins", 10),
                ("Packets (In/Out)", 22), ("Bytes (In/Out)", 22)]
    header = "".join(f"{name:<{width}}" for name, width in columns)
    lines = ["*** Sampled system activity (1000.00ms elapsed) ***", "*** Running tasks ***", header]
    for row in rows:
        lines.append("".join(f"{row.get(name, '0'):<{width}}" for name, width in columns))
    return "\n".join(lines) + "\n*** GPU usage ***\n"


TASKS = task_output([
    {"Name": "ollama", "ID": "123", "GPU ms/s": "250.00", "Bytes Read": "100", "Bytes Written": "300", "Bytes (In/Out)": "10 30"},
    {"Name": "LM Studio", "ID": "234", "GPU ms/s": "500.00", "Bytes Read": "0", "Bytes Written": "600", "Bytes (In/Out)": "60 100"},
])


class ParserTests(unittest.TestCase):
    def test_active_filter_includes_activity_from_any_reported_resource(self):
        rows = [app.Process(1, 0, app.GIB, "/bin/idle"),
                app.Process(2, .1, 0, "/bin/cpu"),
                app.Process(3, 0, 0, "/bin/gpu", gpu_percent=1),
                app.Process(4, 0, 0, "/bin/io", io_percent=1),
                app.Process(5, 0, 0, "/bin/net", net_percent=1)]
        snapshot = app.Snapshot(processes=rows)
        self.assertEqual({p.pid for p in app.selected_processes(snapshot, "memory", True, "")}, {2, 3, 4, 5})
        self.assertEqual(len(app.selected_processes(snapshot, "memory", False, "")), 5)
        rows[1].footprint = 2 * app.GIB
        self.assertEqual(app.selected_processes(snapshot, "footprint", False, "")[0].pid, 2)
    def test_task_columns_provide_gpu_time_and_capacity_percentages(self):
        metrics = app.parse_task_metrics(TASKS, disk_capacity=2000, net_capacity=200)
        self.assertEqual(metrics[123]["gpu_percent"], 25)
        self.assertEqual(metrics[123]["io_percent"], 20)
        self.assertEqual(metrics[234]["net_percent"], 50)
        processes = [app.Process(123, 10, 1024, "/usr/local/bin/ollama"),
                     app.Process(234, 20, 1024, "/Applications/LM Studio"),
                     app.Process(999, 0, 0, "/bin/zsh")]
        app.attach_task_metrics(processes, metrics)
        self.assertEqual(processes[0].gpu_percent, 25)
        self.assertEqual(processes[1].net_percent, 50)
        self.assertIsNone(processes[2].io_percent)
        self.assertEqual(app.selected_processes(app.Snapshot(processes=processes), "io", False, "")[0].pid, 234)

    def test_task_pid_alias_missing_gpu_and_reused_pid(self):
        text = task_output([{"Name": "ollama", "PID": "123", "Bytes Read": "N/A", "Bytes (In/Out)": "0 0"}],
                           pid_label="PID", include_gpu=False)
        metrics = app.parse_task_metrics(text)
        self.assertIsNone(metrics[123]["gpu_percent"])
        self.assertIsNone(metrics[123]["io_percent"])
        self.assertIsNone(metrics[123]["net_percent"])
        self.assertEqual(metrics[123]["net_receive_rate"], 0)
        process = app.Process(123, 10, 1024, "/bin/new-process")
        app.attach_task_metrics([process], metrics)
        self.assertIsNone(process.net_percent)
        self.assertEqual(app.parse_task_metrics("unexpected output"), {})

    def test_capacity_percentages_do_not_depend_on_other_process_traffic(self):
        baseline = app.parse_task_metrics(TASKS, 2000, 200)[123]
        more_traffic = TASKS.replace("600", "900").replace("60 100", "90 900")
        changed = app.parse_task_metrics(more_traffic, 2000, 200)[123]
        self.assertEqual(baseline, changed)
        self.assertEqual(baseline["io_percent"], 20)
        self.assertEqual(baseline["net_percent"], 15)

    def test_task_rates_use_reported_elapsed_time_and_require_it(self):
        metrics = app.parse_task_metrics(TASKS.replace("1000.00ms", "2000.00ms"), 2000, 200)
        self.assertEqual(metrics[123]["io_read_rate"], 50)
        self.assertEqual(metrics[123]["io_percent"], 10)
        self.assertEqual(metrics[123]["net_percent"], 7.5)
        for elapsed in ("", "(0ms elapsed)"):
            metrics = app.parse_task_metrics(TASKS.replace("(1000.00ms elapsed)", elapsed), 2000, 200)
            self.assertIsNone(metrics[123]["io_percent"])
            self.assertIsNone(metrics[123]["net_receive_rate"])
            self.assertEqual(metrics[123]["gpu_percent"], 25)

    def test_full_duplex_capacity_uses_busier_direction_without_clipping(self):
        self.assertEqual(app.capacity_percent(100, 100, 100, duplex=True), 100)
        self.assertEqual(app.capacity_percent(100, 200, 100, duplex=True), 200)
        self.assertEqual(app.capacity_percent(100, 100, 100), 200)
        self.assertIsNone(app.capacity_percent(100, 100, None))
        self.assertIsNone(app.capacity_percent(None, 100, 100))

    def test_unknown_capacity_uses_throughput_for_display_sort_and_activity(self):
        processes = [app.Process(123, 0, 0, "/bin/ollama"), app.Process(234, 0, 0, "/bin/LM Studio")]
        app.attach_task_metrics(processes, app.parse_task_metrics(TASKS))
        for process in processes:
            process.gpu_percent = 0
        snapshot = app.Snapshot(processes=processes)
        self.assertEqual(app.traffic_labels(snapshot), ("IO M/s", "NetM/s"))
        self.assertEqual(app.process_traffic(processes[0], "io", None), 400 / 1024 ** 2)
        self.assertEqual(app.process_traffic(processes[1], "net", None), 160 / 1024 ** 2)
        self.assertEqual([p.pid for p in app.selected_processes(snapshot, "io", True, "")], [234, 123])
        self.assertEqual(app.selected_processes(snapshot, "net", True, "")[0].pid, 234)
        self.assertIsNone(processes[0].io_percent)
        snapshot.disk_capacity_rate = 2000
        snapshot.network_capacity_rate = 200
        self.assertEqual(app.traffic_labels(snapshot), ("IO%", "Net%"))

    def test_network_capacity_only_uses_active_negotiated_full_duplex_links(self):
        def link(name, media="1000baseT <full-duplex>", status="active"):
            return f"{name}: flags=8863<UP,BROADCAST> mtu 1500\n media: autoselect ({media})\n status: {status}\n"
        text = link("lo0") + link("en0") + link("en1", "10Gbase-T <full-duplex>", "inactive")
        self.assertEqual(app.parse_network_capacity(text), 125_000_000)
        self.assertEqual(app.parse_network_capacity(text + link("en2", "2.5Gbase-T <full-duplex>")), 437_500_000)
        self.assertEqual(app.parse_network_capacity(link("en0", "10Gbase-T <full-duplex>")), 1_250_000_000)
        self.assertIsNone(app.parse_network_capacity(text + link("en2", "autoselect")))
        self.assertIsNone(app.parse_network_capacity(link("en0", "100baseTX <half-duplex>")))
        self.assertIsNone(app.parse_network_capacity("unrecognized output"))

    def test_capacity_options_are_positive_finite_and_convert_units(self):
        for option in ("--disk-capacity-mibs", "--net-capacity-mbps"):
            for invalid in ("0", "-1", "nan", "inf", "1e308"):
                with self.subTest(option=option, invalid=invalid), patch("sys.stderr", new=io.StringIO()):
                    with self.assertRaises(SystemExit):
                        app.arguments([option, invalid])
        output = io.StringIO()
        with patch("sys.stdout", new=output):
            self.assertEqual(app.main(["--demo", "--once", "--json", "--disk-capacity-mibs", "1000", "--net-capacity-mbps", "2500"]), 0)
        snapshot = json.loads(output.getvalue())
        self.assertEqual(snapshot["disk_capacity_rate"], 1000 * 1024 ** 2)
        self.assertEqual(snapshot["network_capacity_rate"], 312_500_000)
        self.assertAlmostEqual(snapshot["processes"][0]["io_percent"], 10)

    def test_history_fills_width_without_dropping_peaks_or_inventing_samples(self):
        for width in (1, 16, 60, 80, 160):
            with self.subTest(width=width):
                values = app.fit_history([5] * 30 + [100] + [10] * 29, width)
                self.assertEqual(len(values), width)
                self.assertIn(100, values)
                if width > 1:
                    self.assertEqual(values[0], 5)
                    self.assertEqual(values[-1], 10)
        self.assertEqual(app.fit_history([42], 120), [None] * 118 + [42, 42])
        self.assertEqual(app.fit_history([], 20), [None] * 20)
        self.assertEqual(app.fit_history([1], 0), [])

    def test_power_scale_tracks_new_loads_and_forgets_expired_peaks(self):
        history = app.deque([3], maxlen=60)
        self.assertEqual(app.power_ceiling(history), 10)
        history.append(28)
        self.assertEqual(app.power_ceiling(history), 35)
        history.append(100)
        self.assertEqual(app.power_ceiling(history), 130)
        history.extend([1] * 60)
        self.assertEqual(app.power_ceiling(history), 10)
        self.assertEqual(app.power_ceiling([None]), 10)
        self.assertEqual(app.power_ceiling([3, 60], maximum=40), 40)

    def test_memory_uses_physical_compressor_and_actual_page_size(self):
        values, size, pages = app.memory_values(VM_STAT, app.GIB)
        self.assertEqual(size, 16384)
        self.assertEqual(values["compressed"], 80 * size)
        self.assertEqual(values["used"], (300 + 200 + 20 - 120 - 10 + 150 + 80) * size)
        self.assertEqual(values["free"], 120 * size)
        self.assertEqual(pages["Swapouts"], 34)

    def test_intel_page_size_and_missing_fields(self):
        size, _ = app.parse_vm_stat(VM_STAT.replace("16384", "4096"))
        self.assertEqual(size, 4096)
        with self.assertRaises(ValueError):
            app.parse_vm_stat("command failed")
        with self.assertRaises(ValueError):
            app.parse_vm_stat("Mach Virtual Memory Statistics: (page size of 16384 bytes)")

    def test_swap_units_and_zero(self):
        self.assertEqual(app.parse_swap("total = 2048.00M used = 542.25M free = 1505.75M (encrypted)"),
                         (int(542.25 * 1024 ** 2), 2 * app.GIB))
        self.assertEqual(app.parse_swap("total = 0.00M used = 0.00M free = 0.00M"), (0, 0))
        self.assertEqual(app.parse_swap("total = 1G used = 128K"), (128 * 1024, app.GIB))
        with self.assertRaises(ValueError):
            app.parse_swap("unavailable")

    def test_gpu_active_residency_not_requested_state(self):
        self.assertEqual(app.parse_gpu(GPU), dict(gpu_percent=81.25, gpu_watts=4.567, gpu_mhz=1128))
        self.assertEqual(app.parse_gpu("GPU HW active residency: 0.00%\nGPU Power: 0 mW")["gpu_percent"], 0)
        self.assertEqual(app.parse_gpu("GPU Power: 1.25 W")["gpu_watts"], 1.25)

    def test_missing_gpu_metrics_are_unavailable_not_idle(self):
        self.assertEqual(app.parse_gpu("GPU SW requested state: (P1 : 100%)"),
                         dict(gpu_percent=None, gpu_watts=None, gpu_mhz=None))
        self.assertIsNone(app.parse_gpu("GPU HW active residency: 101%")["gpu_percent"])

    def test_power_converts_watts_and_preserves_reported_total(self):
        self.assertEqual(app.parse_power(GPU + POWER),
                         dict(cpu_watts=2.5, ane_watts=.125, combined_watts=7.192))
        self.assertEqual(app.parse_power("CPU Power: 1.5 W\nANE Power: 0 mW\n"),
                         dict(cpu_watts=1.5, ane_watts=0, combined_watts=None))
        self.assertIsNone(app.parse_power("GPU Power: 500 mW")["combined_watts"])

    def test_cpu_uses_all_core_delta_and_handles_counter_wrap(self):
        result = app.cpu_usage((100, 50, 500, 10), (130, 60, 555, 15))
        self.assertEqual(result, dict(cpu_percent=45, cpu_user=35, cpu_system=10))
        self.assertEqual(app.cpu_usage((0, 0, 0, 0), (0, 0, 100, 0))["cpu_percent"], 0)
        self.assertEqual(app.cpu_usage((0xFFFFFFFE, 0, 0, 0), (2, 0, 4, 0))["cpu_percent"], 50)
        self.assertIsNone(app.cpu_usage((1, 2, 3, 4), (1, 2, 3, 4))["cpu_percent"])

    def test_graphs_scale_power_in_watts_and_keep_unknowns(self):
        self.assertEqual(app.sparkline([0, None, 10], 3, 10), "▁?█")
        self.assertEqual(app.sparkline([0, 5, 10], 2, 10, unicode=False), "=@")

    def test_stacked_meters_preserve_categories_and_handle_missing_values(self):
        self.assertEqual(app.meter_cells([(35, 2), (10, 4)], 20),
                         ([2] * 7 + [4] * 2 + [7] * 11, True))
        cells, known = app.meter_cells([(80, 2), (80, 4)], 10)
        self.assertTrue(known)
        self.assertEqual(len(cells), 10)
        self.assertEqual(app.meter_cells([(None, 2)], 10), ([7] * 10, False))
        self.assertEqual([app.load_color(v) for v in (0, 50, 70, 90, None)], [2, 3, 6, 4, 7])
        self.assertEqual([app.gpu_color(v) for v in (0, 50, 64.9, 65, 100, None)], [2, 2, 2, 4, 4, 7])

    def test_processes_allow_spaces_in_paths_and_multicore_cpu(self):
        rows = app.parse_processes(" 123 1 241.5 1048576 /Applications/LM Studio.app/Contents/MacOS/LM Studio\ninvalid\n")
        self.assertEqual(rows[0].rss, app.GIB)
        self.assertEqual(rows[0].cpu, 241.5)
        snapshot = app.Snapshot(processes=rows + [app.Process(2, 1, 2 * app.GIB, "/bin/zsh")])
        self.assertEqual(app.selected_processes(snapshot, "memory", False, "")[0].pid, 2)
        self.assertEqual(app.selected_processes(snapshot, "cpu", True, "STUDIO")[0].pid, 123)

    def test_control_characters_cannot_reach_terminal(self):
        self.assertEqual(app.clean("name\x1b[2J\n"), "name?[2J?")


class CpuMeterTests(unittest.TestCase):
    def test_per_core_deltas_are_independent(self):
        meter = app.CpuMeter(per_core=True)
        with patch.object(meter, "read", side_effect=[(0, 0, 0, 0), (40, 20, 140, 0)]), \
                patch.object(meter, "read_cores", side_effect=[[(0, 0, 0, 0), (0, 0, 0, 0)],
                                                              [(40, 10, 50, 0), (0, 10, 90, 0)]]), \
                patch.object(app.time, "sleep"):
            meter.start()
            sample = meter.finish()
        self.assertEqual([core["cpu_percent"] for core in sample["cpu_cores"]], [50, 10])
        self.assertEqual(sample["cpu_percent"], 30)

    def test_native_core_buffer_is_read_and_released(self):
        ticks = (app.ctypes.c_int32 * 8)(1, 2, 3, 4, 5, 6, 7, 8)
        def native(host, flavor, cores, data, count):
            self.assertEqual(flavor, 2)
            app.ctypes.cast(cores, app.ctypes.POINTER(app.ctypes.c_uint32))[0] = 2
            app.ctypes.cast(count, app.ctypes.POINTER(app.ctypes.c_uint32))[0] = 8
            app.ctypes.cast(data, app.ctypes.POINTER(app.ctypes.POINTER(app.ctypes.c_int32)))[0] = app.ctypes.cast(ticks, app.ctypes.POINTER(app.ctypes.c_int32))
            return 0
        release = Mock(return_value=0)
        meter = app.CpuMeter(True)
        meter.library = SimpleNamespace(host_processor_info=native, vm_deallocate=release)
        meter.host, meter.task = 1, 2
        self.assertEqual(meter.read_cores(), [(1, 2, 3, 4), (5, 6, 7, 8)])
        self.assertEqual(release.call_args.args[0], 2)
        self.assertEqual(release.call_args.args[2], 32)

    def test_short_cpu_window_waits_before_reading_delta(self):
        meter = app.CpuMeter()
        with patch.object(meter, "read", side_effect=[(0, 0, 0, 0), (30, 20, 50, 0)]), \
                patch.object(app.time, "monotonic", side_effect=[1, 1.02]), \
                patch.object(app.time, "sleep") as sleep:
            meter.start()
            self.assertEqual(meter.finish()["cpu_percent"], 50)
        self.assertAlmostEqual(sleep.call_args.args[0], .08)


class SystemPowerTests(unittest.TestCase):
    def reader(self, value=22.5, size=4, type_code=b"flt ", error_command=None):
        reader = app.SystemPowerReader()
        reader.task = 1
        library = Mock()
        library.IOServiceMatching.return_value = 10
        library.IOServiceGetMatchingService.return_value = 11
        def open_service(service, task, kind, output):
            app.ctypes.cast(output, app.ctypes.POINTER(app.ctypes.c_uint32)).contents.value = 12
            return 0
        library.IOServiceOpen.side_effect = open_service
        self.commands = []
        def query(connection, selector, request, request_size, response, response_size):
            self.assertEqual(selector, 2)
            self.assertEqual(request_size, 80)
            incoming = app.ctypes.cast(request, app.ctypes.POINTER(app.SMCData)).contents
            output = app.ctypes.cast(response, app.ctypes.POINTER(app.SMCData)).contents
            self.assertEqual(incoming.key, int.from_bytes(b"PSTR", "big"))
            self.commands.append(incoming.command)
            if incoming.command == error_command:
                output.result = 132
            elif incoming.command == 9:
                output.info.size, output.info.type = size, int.from_bytes(type_code, "big")
            elif incoming.command == 5:
                self.assertEqual(incoming.info.size, size)
                if type_code == b"ioft" and size == 8:
                    output.bytes[:8] = int(round(value * 65536)).to_bytes(8, "little")
                else:
                    output.bytes[:4] = app.struct.pack("<f", value)
            else:
                self.fail("Unexpected SMC operation (must be metadata/read only)")
            return 0
        library.IOConnectCallStructMethod.side_effect = query
        reader.library = library
        return reader

    def test_smc_message_layout_and_real_buffer_read(self):
        self.assertEqual(app.ctypes.sizeof(app.SMCData), 80)
        self.assertEqual(app.SMCData.info.offset, 28)
        self.assertEqual(app.SMCData.command.offset, 42)
        self.assertEqual(app.SMCData.bytes.offset, 48)
        reader = self.reader()
        self.assertEqual(reader.read(), 22.5)
        self.assertEqual(self.commands, [9, 5])
        self.assertIn("PSTR", reader.status)
        reader.library.IOObjectRelease.assert_called_once_with(11)
        reader.library.IOServiceClose.assert_called_once_with(12)

    def test_unavailable_invalid_and_unknown_sensor_data_never_fall_back_to_chip_power(self):
        for kwargs in (dict(value=0), dict(value=-1), dict(value=float("nan")), dict(value=float("inf")),
                       dict(size=8), dict(type_code=b"ioft"), dict(error_command=9), dict(error_command=5)):
            with self.subTest(kwargs=kwargs):
                reader = self.reader(**kwargs)
                self.assertIsNone(reader.read())
                self.assertIn("unavailable", reader.status.lower())
                reader.library.IOServiceClose.assert_called_once_with(12)
                self.assertTrue(all(command in (9, 5) for command in self.commands))

    def test_ioft_power_format_is_decoded_using_metadata_size(self):
        reader = self.reader(value=22.5, size=8, type_code=b"ioft")
        self.assertEqual(reader.read(), 22.5)
        self.assertEqual(self.commands, [9, 5])
        reader.library.IOServiceClose.assert_called_once_with(12)
        self.assertIsNone(app.decode_smc_power(b"ioft", b"\x00" * 8))
        self.assertIsNone(app.decode_smc_power(b"flt ", b"\x00" * 8))

    def test_smc_open_failure_releases_service_without_leaking_connection(self):
        reader = self.reader()
        reader.library.IOServiceOpen.side_effect = None
        reader.library.IOServiceOpen.return_value = 1
        self.assertIsNone(reader.read())
        reader.library.IOObjectRelease.assert_called_once_with(11)
        reader.library.IOServiceClose.assert_not_called()
        reader.library.IOConnectCallStructMethod.assert_not_called()

    def test_smc_library_unavailable_is_cached(self):
        reader = app.SystemPowerReader()
        with patch.object(reader, "load", side_effect=OSError("framework unavailable")) as load:
            self.assertIsNone(reader.read())
            self.assertIsNone(reader.read())
        load.assert_called_once()

    def test_short_driver_response_is_unavailable_and_connection_is_closed(self):
        reader = self.reader()
        def short_response(connection, selector, request, request_size, response, size):
            app.ctypes.cast(size, app.ctypes.POINTER(app.ctypes.c_size_t)).contents.value = 4
            return 0
        reader.library.IOConnectCallStructMethod.side_effect = short_response
        self.assertIsNone(reader.read())
        reader.library.IOServiceClose.assert_called_once_with(12)

    def test_component_row_keeps_all_three_values_within_narrow_panel(self):
        snapshot = app.Snapshot(cpu_watts=100, gpu_watts=100, ane_watts=100)
        for width in (32, 43, 66):
            fragments = app.component_power_fragments(snapshot, width)
            line = "".join(text for text, color in fragments)
            self.assertLessEqual(len(line), width)
            self.assertIn("CPU", line)
            self.assertIn("GPU", line)
            self.assertTrue("ANE" in line or "Neural Engine" in line)
            self.assertEqual(line.count("100.00"), 3)
            self.assertEqual([color for text, color in fragments], [2, 1, 5])
            fragments = app.component_power_fragments(snapshot, width, other=100)
            line = "".join(text for text, color in fragments)
            self.assertLessEqual(len(line), width)
            self.assertIn("Other", line)
            self.assertLess(line.index("ANE") if "ANE" in line else line.index("Neural Engine"), line.index("Other"))
            self.assertEqual([color for text, color in fragments], [2, 1, 5, 6])


class PowerBreakdownAndCompatibilityTests(unittest.TestCase):
    def test_other_is_system_minus_reported_chip_exactly_once(self):
        snapshot = app.Snapshot(cpu_watts=4, gpu_watts=4, ane_watts=1, combined_watts=10, system_watts=25)
        breakdown = app.power_breakdown(snapshot)
        self.assertEqual(breakdown["other"], 15)
        self.assertEqual(breakdown["scope"], "system")
        self.assertEqual(breakdown["total"], 25)
        self.assertEqual([color for name, value, color in breakdown["parts"]], [2, 1, 5, 6])
        self.assertAlmostEqual(sum(value for name, value, color in breakdown["parts"][:3]), 10)
        self.assertAlmostEqual(sum(value for name, value, color in breakdown["parts"]), 25)
        snapshot.system_watts = None
        chip_only = app.power_breakdown(snapshot)
        self.assertEqual(chip_only["scope"], "chip")
        self.assertEqual(len(chip_only["parts"]), 3)
        self.assertIsNone(chip_only["other"])
        self.assertAlmostEqual(sum(value for name, value, color in chip_only["parts"]), 10)

    def test_negative_or_unknown_residual_is_not_fabricated(self):
        snapshot = app.Snapshot(cpu_watts=4, gpu_watts=4, ane_watts=2, combined_watts=10, system_watts=9)
        self.assertIsNone(app.power_breakdown(snapshot)["other"])
        self.assertEqual(len(app.power_breakdown(snapshot)["parts"]), 3)
        snapshot.combined_watts = None
        snapshot.system_watts = 20
        self.assertIsNone(app.power_breakdown(snapshot)["other"])
        snapshot.combined_watts = 10
        snapshot.cpu_watts = None
        self.assertIsNone(app.power_breakdown(snapshot)["parts"][0][1])
        self.assertEqual(app.power_breakdown(snapshot)["other"], 10)

    def test_zero_chip_power_and_zero_residual_are_valid(self):
        snapshot = app.Snapshot(cpu_watts=0, gpu_watts=0, ane_watts=0, combined_watts=0, system_watts=12)
        self.assertEqual(app.power_breakdown(snapshot)["other"], 12)
        snapshot.cpu_watts = snapshot.gpu_watts = snapshot.ane_watts = 4
        snapshot.combined_watts = 12
        self.assertEqual(app.power_breakdown(snapshot)["other"], 0)
        self.assertEqual(len(app.power_breakdown(snapshot)["parts"]), 4)

    def test_gpu_label_and_frequency_variants_do_not_use_chip_model_names(self):
        for prefix in ("GPU HW", "GPU"):
            text = f"{prefix} active residency: 42.5%\n{prefix} active frequency: 1.25 GHz\nGPU Power: 1.25 W"
            self.assertEqual(app.parse_gpu(text), dict(gpu_percent=42.5, gpu_mhz=1250, gpu_watts=1.25))
        self.assertIsNone(app.read_power_watts("CPU Power: -1 W", "CPU Power"))
        self.assertIsNone(app.read_power_watts("CPU Power: 1e999 W", "CPU Power"))
        self.assertEqual(app.read_power_watts("CPU Power: 1.25e3 mW", "CPU Power"), 1.25)

    def test_wide_core_layout_accommodates_large_core_counts(self):
        for count in (8, 12, 16, 24, 32, 64):
            columns, cell, rows = app.core_layout(count, 66)
            self.assertEqual(columns, 4)
            self.assertGreaterEqual(cell, 16)
            self.assertGreaterEqual(rows * columns, count)
        self.assertEqual(app.core_layout(8, 32), (2, 16, 4))

    def test_sampler_negotiates_and_caches_rejected_capabilities_individually(self):
        collector = app.Collector.__new__(app.Collector)
        collector.interval = 1
        collector.power_samplers = ["tasks", "cpu_power", "gpu_power"]
        collector.task_flags = ["--show-process-io", "--show-process-netstats"]
        collector.task_sampling = True
        commands = []
        def run(command, **kwargs):
            commands.append(command)
            if "--show-process-netstats" in command:
                raise RuntimeError("unknown option '--show-process-netstats'; supported: --show-process-io")
            if "gpu_power" in command[command.index("--samplers") + 1]:
                raise RuntimeError("unsupported sampler: gpu_power; available samplers: tasks cpu_power")
            return POWER
        with patch.object(app, "run", side_effect=run), patch.object(app.os, "geteuid", return_value=0):
            self.assertEqual(collector.sample_power(), POWER)
            self.assertEqual(collector.sample_power(), POWER)
        self.assertEqual(len(commands), 4)
        self.assertEqual(collector.power_samplers, ["tasks", "cpu_power"])
        self.assertEqual(collector.task_flags, ["--show-process-io"])
        self.assertTrue(collector.task_sampling)
        self.assertTrue(all("--show-process-gpu" not in command for command in commands))


class SessionAndThermalTests(unittest.TestCase):
    def test_session_means_and_peaks_ignore_unknowns_and_outlive_graph_history(self):
        session = app.SessionStats()
        first = session.update(app.Snapshot(cpu_percent=0, gpu_percent=20, total=24 * app.GIB, used=2 * app.GIB), 0)
        self.assertEqual(first.cpu_average, 0)
        last = session.update(app.Snapshot(cpu_percent=100, gpu_percent=None, total=24 * app.GIB, used=4 * app.GIB), 1)
        self.assertEqual(last.cpu_average, 50)
        self.assertEqual(last.gpu_average, 20)
        self.assertEqual(last.memory_average, 3 * app.GIB)
        self.assertEqual(last.memory_peak, 4 * app.GIB)
        for now in range(2, 102):
            last = session.update(app.Snapshot(cpu_percent=0, gpu_percent=0), now)
        self.assertEqual(last.cpu_peak, 100)
        self.assertEqual(last.gpu_peak, 20)
        self.assertAlmostEqual(last.cpu_average, 100 / 102)
        self.assertEqual(last.memory_average, 3 * app.GIB)
        invalid = session.update(app.Snapshot(cpu_percent=float("nan"), gpu_percent=-1), 102)
        self.assertEqual(invalid.cpu_average, last.cpu_average)
        self.assertEqual(invalid.gpu_average, last.gpu_average)
        self.assertIsNone(invalid.energy_wh)

    def test_energy_uses_monotonic_time_trapezoids_and_skips_missing_intervals(self):
        session = app.SessionStats()
        self.assertEqual(session.update(app.Snapshot(combined_watts=10), 0).energy_wh, 0)
        second = session.update(app.Snapshot(combined_watts=30), 3600)
        self.assertEqual(second.energy_wh, 20)
        self.assertEqual(second.energy_seconds, 3600)
        self.assertEqual(session.update(app.Snapshot(), 4000).energy_wh, 20)
        self.assertEqual(session.update(app.Snapshot(combined_watts=20), 5000).energy_wh, 20)
        last = session.update(app.Snapshot(combined_watts=20), 6800)
        self.assertEqual(last.energy_wh, 30)
        self.assertEqual(last.energy_seconds, 5400)
        self.assertEqual(session.update(app.Snapshot(combined_watts=float("inf")), 7000).energy_wh, 30)

    def test_thermal_reader_maps_native_states_and_drains_autorelease_pool(self):
        reader = app.ThermalReader()
        reader.library = SimpleNamespace(objc_getClass=lambda name: {b"NSAutoreleasePool": 10, b"NSProcessInfo": 20}[name],
                                         sel_registerName=lambda name: name)
        handles = {(10, b"alloc"): 30, (30, b"init"): 40, (20, b"processInfo"): 50}
        reader.pointer = lambda receiver, selector: handles[receiver, selector]
        reader.void = Mock()
        for level, state in ((0, "nominal"), (1, "fair"), (2, "serious"), (3, "critical"), (99, "unknown")):
            reader.integer = Mock(return_value=level)
            self.assertEqual(reader.read(), state)
            reader.integer.assert_called_once_with(50, b"thermalState")
            reader.void.assert_called_with(40, b"drain")
        reader.integer.side_effect = RuntimeError("state unavailable")
        self.assertEqual(reader.read(), "unknown")
        reader.void.assert_called_with(40, b"drain")

    def test_thermal_binding_failure_is_unknown_and_cached(self):
        reader = app.ThermalReader()
        with patch.object(reader, "load", side_effect=OSError("framework unavailable")) as load:
            self.assertEqual(reader.read(), "unknown")
            self.assertEqual(reader.read(), "unknown")
        load.assert_called_once()

    def test_process_tree_preserves_ancestry_sibling_order_and_individual_metrics(self):
        rows = [app.Process(10, 5, 100, "/parent", ppid=1),
                app.Process(11, 99, 200, "/child", ppid=10),
                app.Process(12, 10, 50, "/child2", ppid=10),
                app.Process(13, 1, 25, "/grandchild", ppid=11),
                app.Process(20, 50, 500, "/other", ppid=1)]
        snapshot = app.Snapshot(processes=rows)
        result = app.process_rows(snapshot, "cpu", False, "", True)
        self.assertEqual([process.pid for process, prefix in result], [20, 10, 11, 13, 12])
        self.assertEqual([prefix for process, prefix in result], ["", "", "├─ ", "│  └─ ", "└─ "])
        self.assertEqual(rows[0].rss, 100)
        self.assertEqual(rows[0].cpu, 5)
        self.assertEqual(app.process_rows(snapshot, "cpu", False, "child", True)[0][0].pid, 11)
        self.assertEqual(app.process_rows(snapshot, "cpu", False, "child", True)[0][1], "")
        self.assertIn("|- ", [prefix for process, prefix in app.process_rows(snapshot, "cpu", False, "", True, False)])
        flat = app.process_rows(snapshot, "cpu", False, "", False)
        self.assertEqual(flat[0][0].pid, 11)
        self.assertTrue(all(prefix == "" for process, prefix in flat))

    def test_process_tree_handles_cycles_self_parent_and_missing_parents(self):
        rows = [app.Process(1, 0, 0, "/a", ppid=2), app.Process(2, 0, 0, "/b", ppid=1),
                app.Process(3, 0, 0, "/c", ppid=3), app.Process(4, 0, 0, "/d", ppid=99)]
        result = app.process_rows(app.Snapshot(processes=rows), "cpu", False, "", True)
        self.assertEqual(len(result), 4)
        self.assertEqual({process.pid for process, prefix in result}, {1, 2, 3, 4})


class FootprintTests(unittest.TestCase):
    def test_native_footprint_uses_correct_layout_and_keeps_bytes(self):
        self.assertEqual(app.ctypes.sizeof(app.RusageInfoV0), 96)
        self.assertEqual(app.RusageInfoV0.phys_footprint.offset, 72)
        def native(pid, flavor, buffer):
            self.assertEqual((pid, flavor), (123, 0))
            usage = app.ctypes.cast(buffer, app.ctypes.POINTER(app.RusageInfoV0)).contents
            usage.resident_size = 100
            usage.phys_footprint = 456
            return 0
        reader = app.FootprintReader()
        reader.library = SimpleNamespace(proc_pid_rusage=native)
        self.assertEqual(reader.read(123), 456)
        reader.library.proc_pid_rusage = lambda *args: -1
        self.assertIsNone(reader.read(123))

    def test_missing_library_returns_unavailable_without_retrying(self):
        reader = app.FootprintReader()
        with patch.object(app.ctypes, "CDLL", side_effect=OSError("unavailable")) as load:
            self.assertIsNone(reader.read(1))
            self.assertIsNone(reader.read(2))
        load.assert_called_once()


class DiskMeterTests(unittest.TestCase):
    def test_plist_reads_storage_counters_and_deduplicates_ids(self):
        record = {"IORegistryEntryID": 42,
                  "Statistics": {"Bytes (Read)": 100, "Bytes (Write)": 200}}
        text = app.plistlib.dumps([record, record]).decode()
        self.assertEqual(app.parse_disks(text), {42: (100, 200)})
        with self.assertRaises(ValueError):
            app.parse_disks(app.plistlib.dumps([]).decode())
        with self.assertRaises(ValueError):
            app.parse_disks("<plist><array>broken")

    def test_rates_use_real_elapsed_time_and_ignore_new_devices(self):
        meter = app.DiskMeter()
        with patch.object(meter, "read", side_effect=[
                (10, {1: (100, 200), 2: (300, 400)}),
                (12, {1: (300, 300), 2: (500, 700), 3: (10 ** 12, 10 ** 12)}),
                (16, {1: (700, 500), 2: (900, 1300), 3: (10 ** 12, 10 ** 12)})]):
            meter.start()
            first = meter.finish()
            meter.start()  # Must retain the last baseline, not read again.
            second = meter.finish()
        self.assertEqual((first["disk_read_rate"], first["disk_write_rate"]), (200, 200))
        self.assertEqual((second["disk_read_rate"], second["disk_write_rate"]), (200, 200))

    def test_reset_or_removed_disks_do_not_create_spikes(self):
        meter = app.DiskMeter()
        with patch.object(meter, "read", side_effect=[
                (10, {1: (1000, 1000), 2: (100, 100)}),
                (12, {1: (0, 0), 3: (999999, 999999)}),
                (14, {1: (0, 0), 3: (999999, 999999)})]):
            meter.start()
            self.assertIsNone(meter.finish()["disk_read_rate"])
            idle = meter.finish()
        self.assertEqual(idle["disk_read_rate"], 0)
        self.assertEqual(idle["disk_write_rate"], 0)


NETWORK = """Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
lo0 16384 <Link#1> - 10 0 999999 10 0 999999 0
en0 1500 <Link#4> aa:bb:cc:dd:ee:ff 10 0 1000 20 0 2000 0
en0 1500 192.168.1 192.168.1.2 10 - 1000 20 - 2000 -
en0 1500 fe80:: fe80::1 10 - 1000 20 - 2000 -
en1 1500 <Link#5> aa:bb:cc:dd:ee:11 1 0 3000 2 0 4000 0
en9* 1500 <Link#8> aa:bb:cc:dd:ee:22 1 0 9000 2 0 9000 0
utun0 1500 <Link#9> 10 0 5000 10 0 6000 0
"""


class NetworkMeterTests(unittest.TestCase):
    def test_parser_deduplicates_addresses_and_defaults_to_physical_interfaces(self):
        self.assertEqual(app.parse_network(NETWORK),
                         {("en0", "<Link#4>"): (1000, 2000), ("en1", "<Link#5>"): (3000, 4000)})
        self.assertEqual(app.parse_network(NETWORK, "utun0"), {("utun0", "<Link#9>"): (5000, 6000)})
        with self.assertRaises(ValueError):
            app.parse_network("invalid output")
        with self.assertRaises(ValueError):
            app.parse_network(NETWORK, "en99")

    def test_network_rates_ignore_reattached_or_reset_interfaces(self):
        meter = app.NetworkMeter()
        with patch.object(meter, "read", side_effect=[
                (10, {("en0", 1): (100, 100)}),
                (12, {("en0", 1): (500, 300), ("en1", 2): (99999, 99999)}),
                (14, {("en0", 3): (999999, 999999), ("en1", 2): (0, 0)})]):
            meter.start()
            rates = meter.finish()
            reset = meter.finish()
        self.assertEqual(rates["network_receive_rate"], 200)
        self.assertEqual(rates["network_send_rate"], 100)
        self.assertIsNone(reset["network_receive_rate"])



class CollectorTests(unittest.TestCase):
    def setUp(self):
        cpu = patch.object(app, "CpuMeter")
        self.cpu = cpu.start().return_value
        self.cpu.finish.return_value = dict(cpu_percent=45, cpu_user=35, cpu_system=10)
        self.addCleanup(cpu.stop)
        footprints = patch.object(app, "FootprintReader")
        self.footprints = footprints.start().return_value
        self.footprints.read.return_value = 2 * app.GIB
        self.addCleanup(footprints.stop)
        disk = patch.object(app, "DiskMeter")
        self.disk = disk.start().return_value
        self.disk.finish.return_value = dict(disk_read_rate=1024, disk_write_rate=2048,
                                           disk_status="test storage counters")
        self.addCleanup(disk.stop)
        network = patch.object(app, "NetworkMeter")
        self.network = network.start().return_value
        self.network.finish.return_value = dict(network_receive_rate=1024, network_send_rate=2048,
                                              network_status="test network counters")
        self.addCleanup(network.stop)

    def command(self, command, **kwargs):
        key = command[-1]
        if key == "hw.memsize":
            return str(16 * app.GIB)
        if key == "machdep.cpu.brand_string":
            return "Apple M2"
        if command[0] == "/usr/bin/vm_stat":
            return VM_STAT
        if key == "vm.swapusage":
            return "total = 1024.00M used = 128.00M free = 896.00M"
        if key == "kern.memorystatus_vm_pressure_level":
            return "2"
        if command[0] == "/bin/ps":
            return "123 1 125.0 1048576 /usr/local/bin/ollama"
        raise RuntimeError("sudo: a password is required")

    def test_network_capacity_refreshes_and_manual_reference_skips_detection(self):
        speeds = iter(("1000baseT", "100baseTX"))
        calls = []
        def commands(command, **kwargs):
            calls.append(command)
            if command[0] == "/sbin/ifconfig":
                return f"en0: flags=8863<UP> mtu 1500\n media: autoselect ({next(speeds)} <full-duplex>)\n status: active\n"
            return self.command(command, **kwargs)
        with patch.object(app, "run", side_effect=commands):
            collector = app.Collector(1, no_gpu=True)
            self.assertEqual(collector.sample().network_capacity_rate, 125_000_000)
            self.assertEqual(collector.sample().network_capacity_rate, 12_500_000)
            calls.clear()
            snapshot = app.Collector(1, no_gpu=True, disk_capacity=2000, net_capacity=200).sample()
        self.assertNotIn(["/sbin/ifconfig", "-a"], calls)
        self.assertEqual(snapshot.network_capacity_rate, 200)
        self.assertEqual(snapshot.disk_capacity_rate, 2000)
        self.assertIn("Manual", snapshot.network_capacity_source)

    def test_chip_brand_is_not_an_allowlist_and_missing_brand_is_not_fatal(self):
        for brand in ("Apple M1", "Apple M2 Max", "Apple M3 Ultra", "Apple M4", "Apple M5 Pro", "Apple M99", None):
            def commands(command, **kwargs):
                if command[-1] == "machdep.cpu.brand_string":
                    if brand is None:
                        raise RuntimeError("unknown oid")
                    return brand
                return self.command(command, **kwargs)
            with self.subTest(brand=brand), patch.object(app, "run", side_effect=commands):
                collector = app.Collector(1, no_gpu=True)
                self.assertEqual(collector.chip, brand or "Apple Silicon")
                self.assertEqual(collector.sample().cpu_percent, 45)

    def test_no_sudo_still_collects_memory_and_processes(self):
        with patch.object(app, "run", side_effect=self.command), patch.object(app.os, "geteuid", return_value=501):
            snapshot = app.Collector(1).sample()
        self.assertIsNone(snapshot.gpu_percent)
        self.assertIn("sudo -v", snapshot.gpu_status)
        self.assertEqual(snapshot.pressure, "warning")
        self.assertEqual(snapshot.total, 16 * app.GIB)
        self.assertEqual(len(snapshot.processes), 1)
        self.assertFalse(snapshot.errors)
        self.assertEqual(snapshot.processes[0].footprint, 2 * app.GIB)

    def test_swap_rates_use_elapsed_time_not_requested_interval(self):
        with patch.object(app, "run", side_effect=self.command), patch.object(app.time, "monotonic", side_effect=[10, 10, 12, 12]):
            collector = app.Collector(1, no_gpu=True)
            first = collector.sample()
            collector.previous_swap = (10, 10, 30)
            second = collector.sample()
        self.assertIsNone(first.swap_in_rate)
        self.assertEqual(second.swap_in_rate, 2 * 16384 / 2)
        self.assertEqual(second.swap_out_rate, 4 * 16384 / 2)

    def test_unknown_pressure_is_not_fabricated(self):
        def commands(command, **kwargs):
            if command[-1] == "kern.memorystatus_vm_pressure_level":
                raise RuntimeError("unknown oid")
            return self.command(command, **kwargs)
        with patch.object(app, "run", side_effect=commands):
            snapshot = app.Collector(1, no_gpu=True).sample()
        self.assertEqual(snapshot.pressure, "unknown")

    def test_power_and_gpu_use_one_privileged_sample(self):
        def commands(command, **kwargs):
            if "/usr/bin/powermetrics" in command:
                self.assertIn("tasks,cpu_power,gpu_power", command)
                return TASKS + GPU + POWER
            return self.command(command, **kwargs)
        with patch.object(app, "run", side_effect=commands):
            snapshot = app.Collector(1).sample()
        self.assertEqual(snapshot.combined_watts, 7.192)
        self.assertEqual(snapshot.gpu_percent, 81.25)
        self.assertEqual(snapshot.cpu_percent, 45)
        self.assertIn("Estimated chip power", snapshot.power_status)
        self.assertEqual(snapshot.processes[0].gpu_percent, 25)
        self.assertIsNone(snapshot.processes[0].io_percent)
        self.assertEqual(snapshot.processes[0].io_read_rate, 100)

    def test_task_percentages_use_configured_capacities_in_live_collector(self):
        def commands(command, **kwargs):
            if "/usr/bin/powermetrics" in command:
                return TASKS.replace("1000.00ms", "2000.00ms") + GPU + POWER
            return self.command(command, **kwargs)
        with patch.object(app, "run", side_effect=commands):
            snapshot = app.Collector(1, disk_capacity=2000, net_capacity=200).sample()
        self.assertEqual(snapshot.processes[0].io_percent, 10)
        self.assertEqual(snapshot.processes[0].net_percent, 7.5)
        self.assertIn("Net% ref", snapshot.process_status)

    def test_unsupported_task_flags_fall_back_to_power_only(self):
        commands_seen = []
        def commands(command, **kwargs):
            if "/usr/bin/powermetrics" in command:
                commands_seen.append(command)
                if "tasks,cpu_power,gpu_power" in command:
                    raise RuntimeError("invalid sampler: tasks")
                return GPU + POWER
            return self.command(command, **kwargs)
        with patch.object(app, "run", side_effect=commands):
            collector = app.Collector(1)
            first = collector.sample()
            second = collector.sample()
        self.assertEqual(len(commands_seen), 3)
        self.assertFalse(collector.task_sampling)
        self.assertEqual(second.gpu_percent, 81.25)
        self.assertIsNone(first.processes[0].gpu_percent)

    def test_cpu_failure_does_not_hide_ram_or_power(self):
        self.cpu.start.side_effect = OSError("counters unavailable")
        with patch.object(app, "run", side_effect=self.command):
            snapshot = app.Collector(1, no_gpu=True).sample()
        self.assertIsNone(snapshot.cpu_percent)
        self.assertEqual(snapshot.total, 16 * app.GIB)
        self.assertIn("CPU:", snapshot.errors[0])
        self.assertEqual(snapshot.power_status, "Disabled (--no-gpu)")

    def test_disk_failure_keeps_other_metrics_available(self):
        self.disk.finish.side_effect = RuntimeError("counter access failed")
        with patch.object(app, "run", side_effect=self.command):
            snapshot = app.Collector(1, no_gpu=True).sample()
        self.assertIsNone(snapshot.disk_read_rate)
        self.assertIn("unavailable", snapshot.disk_status)
        self.assertEqual(snapshot.cpu_percent, 45)
        self.assertEqual(snapshot.total, 16 * app.GIB)
        self.assertIsNone(self.disk.previous)

    def test_network_failure_keeps_disk_and_cpu_available(self):
        self.network.finish.side_effect = RuntimeError("network counters unavailable")
        with patch.object(app, "run", side_effect=self.command):
            snapshot = app.Collector(1, no_gpu=True).sample()
        self.assertIsNone(snapshot.network_receive_rate)
        self.assertIn("unavailable", snapshot.network_status)
        self.assertEqual(snapshot.disk_read_rate, 1024)
        self.assertEqual(snapshot.cpu_percent, 45)


class CliTests(unittest.TestCase):
    def test_interactive_mode_collects_cores_for_live_view_toggle(self):
        with patch.object(app.sys.stdout, "isatty", return_value=True), \
                patch.object(app.sys.stdin, "isatty", return_value=True), \
                patch.object(app, "DemoCollector") as collector, \
                patch.object(app, "Sampler"), patch.object(app.curses, "wrapper"):
            self.assertEqual(app.main(["--demo"]), 0)
        self.assertTrue(collector.call_args.args[0])

    def test_demo_per_core_footprint_and_active_filter(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["--demo", "--once", "--json", "--per-core", "--active-only"]), 0)
        record = json.loads(output.getvalue())
        self.assertEqual(len(record["cpu_cores"]), 8)
        self.assertEqual(len(record["processes"]), 3)
        self.assertTrue(all(row["footprint"] is not None for row in record["processes"]))
    def test_max_power_requires_a_valid_positive_value(self):
        self.assertEqual(app.arguments(["--max-power", "40"]).max_power, 40)
        for value in ("nan", "inf", "0", "-1"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                app.arguments(["--max-power", value])
    def test_demo_json_is_marked_and_filters_processes(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["--demo", "--once", "--json", "--filter", "ollama"]), 0)
        record = json.loads(output.getvalue())
        self.assertTrue(record["simulated"])
        self.assertEqual(len(record["processes"]), 1)
        self.assertEqual(record["total"], 16 * app.GIB)
        self.assertGreater(record["cpu_percent"], 0)
        self.assertAlmostEqual(record["combined_watts"], record["cpu_watts"] + record["gpu_watts"] + record["ane_watts"])

    def test_demo_tree_json_contains_parent_ids_and_session_metrics(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["--demo", "--once", "--json", "--tree", "--sort", "net"]), 0)
        record = json.loads(output.getvalue())
        self.assertEqual(record["thermal_state"], "nominal")
        self.assertEqual(record["cpu_average"], record["cpu_percent"])
        self.assertEqual(record["gpu_peak"], record["gpu_percent"])
        self.assertEqual(record["memory_peak"], record["used"])
        self.assertEqual(record["energy_wh"], 0)
        self.assertEqual(record["processes"][0]["pid"], 1234)
        self.assertEqual(record["processes"][1]["ppid"], 1234)
        self.assertEqual(record["processes"][1]["tree_prefix"], "└─ ")

    def test_bad_intervals(self):
        for value in ("nan", "inf", "0", "-1", "61"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                app.arguments(["--interval", value])

    def test_live_mode_rejects_other_platforms(self):
        with patch.object(app.sys, "platform", "linux"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app.main(["--once"]), 2)


class DashboardTests(unittest.TestCase):
    class Terminal:
        def __init__(self, height, width):
            self.height, self.width = height, width
            self.lines = [[" "] * width for _ in range(height)]
            self.calls = []

        def timeout(self, value): pass
        def getmaxyx(self): return self.height, self.width
        def erase(self): pass
        def refresh(self): pass
        def getch(self): return ord("q")

        def addnstr(self, row, col, text, limit, attr):
            self.calls.append((row, col, text[:limit], attr))
            for index, char in enumerate(text[:limit]):
                self.lines[row][col + index] = char

        def drawn_cells(self):
            for row, col, text, attr in self.calls:
                for index, char in enumerate(text):
                    yield row, col + index, char, attr


    def test_system_power_row_and_compact_cpu_gpu_panels(self):
        for width in (76, 100, 144):
            for system_watts in (None, 22.5):
                with self.subTest(width=width, system_watts=system_watts):
                    collector = app.DemoCollector()
                    snapshot = collector.sample()
                    snapshot.system_watts = system_watts
                    terminal = self.Terminal(32, width)
                    with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
                        app.screen(terminal, SimpleNamespace(collector=collector, snapshot=snapshot, error=None), app.arguments(["--demo"]))
                    left = (width - 3) // 2
                    components = "".join(terminal.lines[11][left + 2:])
                    system = "".join(terminal.lines[12][left + 2:])
                    self.assertIn("CPU", components)
                    self.assertIn("GPU", components)
                    self.assertTrue("0.10W" in components.replace(" ", "") or "ANE0.1" in components)
                    if system_watts is None:
                        self.assertIn("Total system power N/A", system)
                    else:
                        self.assertIn("22.50W", system.replace(" ", ""))
                        self.assertNotIn("Other", system)
                        self.assertIn("Other", components)
                    for start, end in ((0, left), (left + 2, width - 1)):
                        history = "".join(terminal.lines[7][start + 2:end - 2])
                        self.assertTrue(history.startswith("Histogram "))
                        self.assertTrue(all(char in "·▁▂▃▄▅▆▇█" for char in history[len("Histogram "):]))
                        details = "".join(terminal.lines[6][start + 2:end - 2])
                        self.assertLessEqual(abs(len(details) - len(details.lstrip()) -
                                                 (len(details) - len(details.rstrip()))), 1)
                        self.assertIn("╰", "".join(terminal.lines[8][start:end]))

    def test_power_histories_are_aligned_and_total_is_not_a_chip_fallback(self):
        for width in (76, 100, 144):
            for system in (None, 100):
                with self.subTest(width=width, system=system):
                    collector = app.DemoCollector()
                    snapshot = collector.sample()
                    snapshot.cpu_watts, snapshot.gpu_watts, snapshot.ane_watts, snapshot.combined_watts = 3, 4, 1, 8
                    snapshot.system_watts = system
                    terminal = self.Terminal(32, width)
                    with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
                        app.screen(terminal, SimpleNamespace(collector=collector, snapshot=snapshot, error=None), app.arguments(["--demo"]))
                    left = (width - 3) // 2
                    right = width - left - 3
                    history_width = (right - 5) // 2
                    total_col = left + 5 + history_width
                    chip = "".join(terminal.lines[14][left + 4:total_col - 1])
                    total = "".join(terminal.lines[14][total_col:width - 3])
                    self.assertIn("Chip", chip)
                    self.assertIn("Total", total)
                    heading = "".join(terminal.lines[10][left + 2:])
                    self.assertIn("[Chip Peak 8.00W]", heading)
                    self.assertIn("[Peak N/A]" if system is None else "[Peak 100.00W]", heading)
                    self.assertNotIn("CPU + GPU + ANE", heading)
                    if system is None:
                        self.assertIn("N/A", total)
                        self.assertNotIn("Other", "".join(terminal.lines[12][left + 2:]))
                    else:
                        self.assertNotIn("N/A", total)
                        self.assertIn("130W", "".join(terminal.lines[9][left + 2:]))
                        self.assertIn("Other", "".join(terminal.lines[11][left + 2:]))
                        self.assertNotIn("Other", "".join(terminal.lines[12][left + 2:]))
                    self.assertTrue(chip.startswith("Chip "))
                    self.assertTrue(total.startswith("Total "))
                    self.assertNotIn("N/A", chip)
                    self.assertNotIn("0-", "".join(terminal.lines[9]))

    def test_large_core_count_uses_wide_layout_without_losing_cores(self):
        collector = app.DemoCollector(per_core=True)
        snapshot = collector.sample()
        snapshot.cpu_cores = [dict(core=index, cpu_percent=50, cpu_user=40, cpu_system=10) for index in range(64)]
        terminal = self.Terminal(36, 144)
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, SimpleNamespace(collector=collector, snapshot=snapshot, error=None), app.arguments(["--demo", "--per-core"]))
        output = "\n".join("".join(line) for line in terminal.lines)
        self.assertNotIn("Resize terminal", output)
        for index in range(64):
            row, col = 6 + index // 4, 2 + (index % 4) * 16
            self.assertEqual("".join(terminal.lines[row][col:col + 2]), f"{index:02d}")

    def test_tree_and_thermal_toggles_with_session_headings(self):
        collector = app.DemoCollector(per_core=True)
        sampler = SimpleNamespace(collector=collector, snapshot=collector.sample(), error=None)
        terminal = self.Terminal(36, 144)
        frames = []
        terminal.erase = lambda: setattr(terminal, "lines", [[" "] * terminal.width for _ in range(terminal.height)])
        terminal.refresh = lambda: frames.append("\n".join("".join(line) for line in terminal.lines))
        keys = iter((ord("t"), ord("h"), ord("t"), ord("h"), ord("q")))
        terminal.getch = lambda: next(keys)
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, sampler, app.arguments(["--demo"]))
        self.assertNotIn("└─ /usr/bin/python3", frames[0])
        self.assertIn("└─ /usr/bin/python3", frames[1])
        self.assertIn("Thermal NOMINAL", frames[1])
        self.assertNotIn("Thermal NOMINAL", frames[2])
        self.assertNotIn("└─ /usr/bin/python3", frames[3])
        self.assertIn("Thermal NOMINAL", frames[4])
        self.assertIn("Avg", frames[0])
        self.assertNotIn("Wh", frames[0])
        self.assertNotIn("/ system-wide", frames[0])
        self.assertNotIn("/ all cores", frames[0])

    def test_process_rows_are_reused_until_sample_or_selection_changes(self):
        collector = app.DemoCollector()
        first, second = collector.sample(), collector.sample()
        second.processes = [app.Process(999, 50, app.GIB, "/new-process")]
        sampler = SimpleNamespace(collector=collector, snapshot=first, error=None)
        terminal = self.Terminal(36, 144)
        keys = iter((-1, ord("m"), ord("c"), ord("f"), ord("i"), ord("n"),
                     ord("t"), ord("a"), -1, -1, ord("q")))
        frames = []
        terminal.erase = lambda: setattr(terminal, "lines", [[" "] * terminal.width for _ in range(terminal.height)])
        def getch():
            key = next(keys)
            if len(frames) == 10:
                sampler.snapshot = second
            return key
        terminal.getch = getch
        terminal.refresh = lambda: frames.append("\n".join("".join(line) for line in terminal.lines))
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False), \
                patch.object(app, "process_rows", wraps=app.process_rows) as build_rows:
            app.screen(terminal, sampler, app.arguments(["--demo"]))
        self.assertEqual(build_rows.call_count, 8)
        self.assertIn("/new-process", frames[-1])
        self.assertNotIn("ollama", frames[-1])

    def test_panel_headings_keep_session_values_at_supported_widths(self):
        snapshot = app.SessionStats().update(app.Snapshot(cpu_percent=100, gpu_percent=100,
            total=24 * app.GIB, used=20 * app.GIB, pressure="critical", combined_watts=25), 0)
        for width in (32, 43, 74):
            for label, value, average, peak in (("BUSY", snapshot.cpu_percent, snapshot.cpu_average, snapshot.cpu_peak),
                                               ("ACTIVE", snapshot.gpu_percent, snapshot.gpu_average, snapshot.gpu_peak)):
                heading = app.utilization_heading(value, average, peak, width, label)
                self.assertLessEqual(len(heading), width)
                self.assertIn("Avg", heading)
                self.assertIn("Peak", heading)
            memory, pressure_title = app.memory_heading(snapshot, width)
            self.assertLessEqual(len(memory), width)
            self.assertIn("Avg 20.0G", memory)
            self.assertIn("Peak 20.0G", memory)
            self.assertNotIn("USED", memory)
            power = app.power_heading(snapshot, 30, width)
            self.assertLessEqual(len(power), width)
            self.assertIn("[Peak", power)
            self.assertIn("[Chip Peak", power)
            self.assertNotIn("Wh", power)

    def test_one_key_toggles_cpu_view_in_both_directions(self):
        collector = app.DemoCollector(per_core=True)
        sampler = SimpleNamespace(collector=collector, snapshot=collector.sample(), error=None)
        terminal = self.Terminal(32, 100)
        frames = []
        terminal.erase = lambda: setattr(terminal, "lines", [[" "] * terminal.width for _ in range(terminal.height)])
        terminal.refresh = lambda: frames.append("\n".join("".join(line) for line in terminal.lines))
        keys = iter((ord("1"), ord("1"), ord("q")))
        terminal.getch = lambda: next(keys)
        args = app.arguments(["--demo"])
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, sampler, args)
        self.assertEqual(len(frames), 3)
        self.assertNotIn("CPU / PER CORE", frames[0])
        self.assertIn("CPU / PER CORE", frames[1])
        self.assertNotIn("CPU / PER CORE", frames[2])
        self.assertIn("1 CPU cores", frames[0])
        self.assertFalse(args.per_core)
        self.assertTrue(collector.per_core)

    def test_one_key_recovers_from_per_core_layout_that_is_too_tall(self):
        collector = app.DemoCollector(per_core=True)
        snapshot = collector.sample()
        snapshot.cpu_cores *= 5
        sampler = SimpleNamespace(collector=collector, snapshot=snapshot, error=None)
        terminal = self.Terminal(24, 76)
        frames = []
        terminal.erase = lambda: setattr(terminal, "lines", [[" "] * terminal.width for _ in range(terminal.height)])
        terminal.refresh = lambda: frames.append("\n".join("".join(line) for line in terminal.lines))
        keys = iter((ord("1"), ord("q")))
        terminal.getch = lambda: next(keys)
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, sampler, app.arguments(["--demo", "--per-core"]))
        self.assertIn("Resize terminal", frames[0])
        self.assertNotIn("Resize terminal", frames[1])
        self.assertIn("DISK I/O", frames[1])

    def test_swap_text_precision_placement_and_capacity_scaling(self):
        collector = app.DemoCollector()
        snapshot = collector.sample()
        snapshot.total = 24 * app.GIB
        snapshot.swap_total = 12 * app.GIB
        snapshot.swap_used = 1.23456789 * app.GIB
        for width in (32, 43, 74, 120):
            with self.subTest(width=width):
                half, usage, suffix, below = app.swap_layout(snapshot, width)
                self.assertNotIn("1.23/12G", suffix)
                self.assertIn("1.23/12G", " ".join(below))
                self.assertIn("%", suffix)
                self.assertAlmostEqual(usage, 1.23456789 / 12 * 100)
                self.assertLessEqual(7 + half + len(suffix), width)
                for line in below:
                    self.assertLessEqual(len(line), width)
                snapshot.total = 12 * app.GIB
                full = app.swap_layout(snapshot, width)[0]
                self.assertEqual(half, round(full / 2))
                snapshot.total = 24 * app.GIB
                self.assertIn("In0.0M/sOut0.0M/s", "".join("".join(below).split()))
                self.assertTrue(below)
        snapshot.swap_used = None
        self.assertIsNone(app.swap_layout(snapshot, 32)[1])
        self.assertIn("N/A/12G", " ".join(app.swap_layout(snapshot, 32)[3]))

    def test_per_core_layout_and_peak_headline_fit_minimum_terminal(self):
        collector = app.DemoCollector(per_core=True)
        snapshot = collector.sample()
        snapshot.cpu_cores[0].update(cpu_percent=100, cpu_user=100, cpu_system=0)
        sampler = SimpleNamespace(collector=collector, snapshot=snapshot, error=None)
        terminal = self.Terminal(24, 76)
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, sampler, app.arguments(["--demo", "--per-core"]))
        output = "\n".join("".join(line) for line in terminal.lines)
        self.assertIn("CPU / PER CORE", output)
        self.assertIn("100%", output)
        self.assertIn("[Peak ", "".join(terminal.lines[12]))
        self.assertIn("Pressure NORMAL", "".join(terminal.lines[11]))
        self.assertIn("DISK I/O", output)
        self.assertIn("NET I/O", output)
        self.assertNotIn("Resize terminal", output)
        for index in range(8):
            row, col = 6 + index // 2, 2 + (index % 2) * 16
            self.assertEqual("".join(terminal.lines[row][col:col + 2]), f"{index:02d}")

    def test_critical_pressure_is_not_truncated_on_narrow_terminal(self):
        collector = app.DemoCollector()
        snapshot = collector.sample()
        snapshot.pressure = "critical"
        terminal = self.Terminal(24, 76)
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, SimpleNamespace(collector=collector, snapshot=snapshot, error=None), app.arguments(["--demo"]))
        self.assertIn("Pressure CRITICAL", "".join(terminal.lines[9][:36]))
        self.assertIn("Avg", "".join(terminal.lines[10][:36]))

    def test_four_panels_fit_supported_terminal_sizes(self):
        collector = app.DemoCollector()
        sampler = SimpleNamespace(collector=collector, snapshot=collector.sample(), error=None)
        sampler.snapshot.processes[0].footprint = None
        # RAM, allocated swap and used swap are GiB. Width is relative to RAM;
        # the fill and percentage are relative to the current swap allocation.
        cases = [(24, 76, 16, 1, .5, "50.0%"), (32, 100, 16, 1, .5, "50.0%"),
                 (40, 160, 16, 1, .5, "50.0%"), (24, 76, 16, 0, 0, "0.0%"),
                 (24, 76, 16, None, None, "N/A"), (24, 76, 16, 24, 12, "50.0%"),
                 (32, 100, 24, 12, 3, "25.0%"), (32, 100, 24, 6, 3, "50.0%")]
        for height, width, ram, swap_total, swap_used, swap_label in cases:
            with self.subTest(size=(height, width), capacity=swap_total, swap=swap_used):
                sampler.snapshot.total = ram * app.GIB
                sampler.snapshot.swap_total = swap_total * app.GIB if swap_total is not None else None
                sampler.snapshot.swap_used = swap_used * app.GIB if swap_used is not None else None
                terminal = self.Terminal(height, width)
                with patch.object(app.curses, "curs_set"), \
                        patch.object(app.curses, "has_colors", return_value=True), \
                        patch.object(app.curses, "start_color"), \
                        patch.object(app.curses, "use_default_colors"), \
                        patch.object(app.curses, "init_pair"), \
                        patch.object(app.curses, "COLORS", 256, create=True), \
                        patch.object(app.curses, "color_pair", side_effect=lambda color: color << 8):
                    args = app.arguments(["--demo", "--max-power", "40"] if height == 40 else ["--demo"])
                    app.screen(terminal, sampler, args)
                output = "\n".join("".join(line) for line in terminal.lines)
                for label in ("CPU", "GPU", "RAM / UNIFIED", "POWER",
                              "Pressure NORMAL", "DISK I/O", "NET I/O", "Read", "Write", "Recv", "Send"):
                    self.assertIn(label, output)
                left = (width - 3) // 2
                cpu_colors = {attr & 0xFF00 for row, col, text, attr in terminal.drawn_cells()
                              if row == 5 and 3 <= col < left - 11 and text == "█"}
                gpu_colors = {attr & 0xFF00 for row, col, text, attr in terminal.drawn_cells()
                              if row == 5 and col > left + 4 and text == "█"}
                self.assertEqual(cpu_colors, {2 << 8, 4 << 8})
                self.assertEqual(gpu_colors, {2 << 8, 4 << 8})
                gpu_history_colors = {attr & 0xFF00 for row, col, text, attr in terminal.drawn_cells()
                                      if row == 7 and col >= left + 10 and text in "▁▂▃▄▅▆▇█"}
                self.assertEqual(gpu_history_colors, {4 << 8})
                detail_lines = app.memory_details(sampler.snapshot, left - 4)
                expected_width, _, suffix, swap_below = app.swap_layout(sampler.snapshot, left - 4)
                swap_row = 12 + len(detail_lines)
                swap_line = "".join(terminal.lines[swap_row][:left])
                self.assertIn("Swap", swap_line)
                self.assertIn(swap_label, swap_line)
                swap_cells = [text for row, col, text, attr in terminal.drawn_cells()
                              if row == swap_row and 8 <= col < 8 + expected_width and text in ("█", "░", "?")]
                self.assertEqual(len(swap_cells), expected_width)
                filled = round(expected_width * swap_used / swap_total) if swap_total else 0
                self.assertEqual(swap_cells.count("█"), filled)
                self.assertIn("40W fixed" if height == 40 else "auto", output)
                self.assertNotIn("+/-", output)
                self.assertIn("Avg", "".join(terminal.lines[10][:left]))
                self.assertIn("Peak", "".join(terminal.lines[10][:left]))
                io_top = 9 + max(7, 5 + len(detail_lines) + len(swap_below))
                details_rendered = " ".join("".join(terminal.lines[row][:left]) for row in range(12, swap_row))
                for label in ("Wired", "Cache", "Comp", "1.20"):
                    self.assertIn(label, details_rendered)
                self.assertIn(suffix.strip(), swap_line)
                swap_area = " ".join("".join(terminal.lines[row][:left]) for row in range(swap_row, io_top - 1))
                self.assertIn("In0.0M/sOut0.0M/s", "".join(swap_area.replace("│", "").split()))
                self.assertNotIn("Pressure NORMAL / Swp", output)
                power_line = "".join(terminal.lines[10][left + 2:])
                self.assertIn("[Peak ", power_line)
                self.assertIn("[Chip Peak ", power_line)
                self.assertNotIn("CPU + GPU + ANE", power_line)
                self.assertTrue(any(row == 10 and text.startswith(" [Peak ") and attr & 0xFF00 == 0
                                    for row, col, text, attr in terminal.calls))
                self.assertNotIn("peak", "".join(terminal.lines[12]).lower())
                expanded = height >= io_top + 12
                for start, end in [(2, left - 2), (left + 4, width - 3)]:
                    colors = {attr & 0xFF00 for row, col, text, attr in terminal.drawn_cells()
                              if row == io_top + 2 and start <= col < end and text in "▁▂▃▄▅▆▇█"}
                    self.assertEqual(colors, {2 << 8} if expanded else {2 << 8, 4 << 8})
                    if expanded:
                        colors = {attr & 0xFF00 for row, col, text, attr in terminal.drawn_cells()
                                  if row == io_top + 3 and start <= col < end and text in "▁▂▃▄▅▆▇█"}
                        self.assertEqual(colors, {4 << 8})
                        graph_columns = [min(col for row, col, text, attr in terminal.drawn_cells()
                                             if row == graph_row and start <= col < end and text in "▁▂▃▄▅▆▇█")
                                         for graph_row in (io_top + 2, io_top + 3)]
                        self.assertEqual(graph_columns[0], graph_columns[1])
                    # Even a single sample draws the whole plot, with muted
                    # placeholders at the start and the newest sample at its end.
                    for graph_row in ((io_top + 2, io_top + 3) if expanded else (io_top + 2,)):
                        trace_columns = {col for row, col, text, attr in terminal.drawn_cells()
                                         if row == graph_row and start <= col < end and text in "·▁▂▃▄▅▆▇█"}
                        self.assertIn(end - 1, trace_columns)
                        self.assertGreater(len(trace_columns), 1)

                if expanded:
                    self.assertNotIn("GPU%", output)
                    for label in ("IO M/s", "Net%", "Foot GiB"):
                        self.assertIn(label, output)
                    self.assertEqual("".join(terminal.lines[io_top + 8][40:48]).strip(), "N/A")


if __name__ == "__main__":
    unittest.main()
