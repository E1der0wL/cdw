"""Print synthetic server metrics as UTF-8 CSV for a CDW command preset."""

import argparse
import csv
from datetime import datetime
import math
import random
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=30)
    parser.add_argument("--delay", type=float, default=3, help="seconds to wait before printing")
    args = parser.parse_args()
    if args.rows < 1 or not math.isfinite(args.delay) or args.delay < 0:
        parser.error("--rows must be positive and --delay must be finite and nonnegative")

    time.sleep(args.delay)
    sys.stdout.reconfigure(encoding="utf-8", newline="")
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(("hostname", "region", "cpu", "memory", "latency", "requests", "status", "collected_at"))
    timestamp = datetime.now().isoformat(sep=" ", timespec="seconds")
    for i in range(args.rows):
        host = f"{('web', 'api', 'db')[i % 3]}-{i // 3 + 1:03d}"
        region = ("서울", "부산", "대전")[(i // 3) % 3]
        cpu = random.randrange(85, 100) if i % 10 == 0 else random.randrange(5, 85)
        memory = f"{random.randrange(1, 16)} GB" if i % 2 else f"{random.randrange(512, 8192)} MB"
        if i % 10 == 9:
            latency = "N/A"
        elif i % 10 == 0:
            latency = f"{random.uniform(1, 3):.2f} seconds"
        else:
            latency = f"{random.randrange(10, 500)} ms"
        out.writerow((host, region, f"{cpu}%", memory, latency, random.randrange(100, 10000),
                      "주의" if cpu >= 85 else "정상", timestamp))


if __name__ == "__main__":
    main()
