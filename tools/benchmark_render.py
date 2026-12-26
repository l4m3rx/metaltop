#!/usr/bin/env python3
"""Measure renderer overhead without a terminal, macOS sensors, or sleeps."""

import argparse
import importlib.util
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", type=Path, default=Path(__file__).resolve().parents[1] / "metaltop.py")
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location("benchmark_app", args.module)
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    collector = app.DemoCollector()
    snapshot = collector.sample()
    snapshot.processes = [app.Process(index + 1, index % 100, index * app.GIB // 100,
                                      "/usr/bin/python3", ppid=1) for index in range(1000)]

    class Terminal:
        def __init__(self, sampler):
            self.sampler = sampler
            self.frames = self.calls = 0

        def timeout(self, value): pass
        def getmaxyx(self): return 36, 144
        def erase(self): pass
        def refresh(self): self.frames += 1
        def addnstr(self, *args): self.calls += 1

        def getch(self):
            if self.frames % 10 == 0:
                self.sampler.snapshot = replace(snapshot, timestamp=snapshot.timestamp + self.frames / 10)
            return ord("q") if self.frames >= 300 else -1

    samples = []
    for _ in range(5):
        sampler = SimpleNamespace(collector=collector, snapshot=snapshot, error=None)
        terminal = Terminal(sampler)
        started = time.process_time()
        with patch.object(app.curses, "curs_set"), patch.object(app.curses, "has_colors", return_value=False):
            app.screen(terminal, sampler, app.arguments(["--demo", "--tree"]))
        samples.append(time.process_time() - started)
    print("Renderer only: 300 frames, 1,000 processes, new sample every 10 frames; median of 5 runs")
    print(f"CPU time: {statistics.median(samples):.4f} s; terminal draw calls: {terminal.calls}")


if __name__ == "__main__":
    main()
