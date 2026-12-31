#!/usr/bin/env python3
"""Sample DSM disk, flashcache and process I/O counters. Output goes to stdout."""

import argparse
from glob import glob
import os
import re
import sys
import time


def read(path):
    with open(path, encoding="ascii", errors="replace") as stream:
        return stream.read()


def disks():
    result = {}
    for line in read("/proc/diskstats").splitlines():
        fields = line.split()
        # Whole drives only. Some older devices use sdX, which can include USB.
        if len(fields) >= 10 and re.fullmatch(r"sata[0-9]+|sd[a-z]+", fields[2]):
            result[fields[2]] = tuple(int(fields[i]) for i in (3, 7, 5, 9))
    return result


def writeback():
    result = {}
    for path in glob("/proc/flashcache/*/flashcache_stats"):
        try:
            match = re.search(r"\bdirty_writeback_kb\s*=\s*(\d+)", read(path))
            if match:
                result[path] = int(match[1])
        except OSError:
            continue
    return result


def processes():
    result = {}
    for path in glob("/proc/[0-9]*"):
        try:
            # Field 22 distinguishes reused PIDs. The parenthesized name may contain ')'.
            start = read(path + "/stat").rsplit(")", 1)[1].split()[19]
            counters = dict(line.split(":", 1) for line in read(path + "/io").splitlines())
            key = (os.path.basename(path), start)
            result[key] = int(counters["read_bytes"]), int(counters["write_bytes"])
        except (OSError, KeyError, ValueError, IndexError):
            continue  # The process exited or its counters are inaccessible.
    return result


def group(pid):
    try:
        # Only a plain DSM slice name. Never display full cgroups, comm or cmdline.
        match = re.search(r":name=synomonitor:/([A-Za-z][A-Za-z0-9_-]{0,62})\.slice(?:/|$)",
                          read("/proc/" + pid + "/cgroup"), re.MULTILINE)
        if match:
            return match[1]
    except OSError:
        pass
    return "?"


def busiest(before, after, seconds):
    rows = []
    for key in before.keys() & after.keys():
        r, w = (new - old for old, new in zip(before[key], after[key]))
        if min(r, w) >= 0 and r + w:
            rows.append((r + w, key[0], r, w))
    return ", ".join(
        f"{pid}@{group(pid)} {r / 1024 / seconds:.1f}/{w / 1024 / seconds:.1f}"
        for _, pid, r, w in sorted(rows, reverse=True)[:3]
    ) or "-"


def snapshot():
    return disks(), writeback(), processes()


def report(before, after, seconds):
    drives, caches, tasks = before
    new_drives, new_caches, new_tasks = after
    parts = []
    # Keep both RAID mirrors separate. Linux counts sectors in 512-byte units.
    for name in sorted(drives.keys() & new_drives.keys()):
        delta = [b - a for a, b in zip(drives[name], new_drives[name])]
        if min(delta) < 0:
            continue
        r, w, sr, sw = delta
        parts.append(f"{name} {(r+w)/seconds:.1f} IOPS {sr/2/seconds:.1f}/{sw/2/seconds:.1f}")
    if not parts:
        parts.append("drives=n/a")
    if caches and caches.keys() == new_caches.keys():
        changes = [new_caches[k] - caches[k] for k in caches]
        if min(changes) >= 0:
            parts.append(f"dirty_writeback_kb=+{sum(changes)}")
    parts.append("top " + busiest(tasks, new_tasks, seconds))
    return " | ".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=120, help="duration in seconds (default 120)")
    parser.add_argument("--interval", type=int, default=5, help="sample period in seconds (default 5)")
    args = parser.parse_args()
    if args.seconds < 1 or args.interval < 1:
        parser.error("duration and interval must be positive")
    if os.geteuid() != 0:
        print("Limited visibility without root. Other processes may be hidden.", file=sys.stderr)
    print("Local time | per-drive IOPS and read/write KiB/s | optional cache delta | "
          "top PID@DSM-group read/write KiB/s (all devices, surviving processes only)", flush=True)
    before = snapshot()
    start = previous = time.monotonic()
    elapsed = 0
    while elapsed < args.seconds:
        elapsed = min(elapsed + args.interval, args.seconds)
        time.sleep(max(0, start + elapsed - time.monotonic()))
        after = snapshot()
        now = time.monotonic()
        print(time.strftime("%Y-%m-%d %H:%M:%S"), report(before, after, now - previous), flush=True)
        before, previous = after, now


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except OSError:
        sys.exit("Cannot read Linux /proc counters. Run on the NAS with /proc mounted.")
