"""Phase 4 fault-injection report: did any client see the vLLM pod die?

    python loadtest/fault_report.py KILLED_EPOCH READY_EPOCH fault.csv fault-ts.csv

READY_EPOCH 0 if the replacement never became Ready during the run.
Standard library only.
"""

from __future__ import annotations

import csv
import sys
from statistics import median


def load(path):
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        r["t0"] = float(r["t_start"])
        r["t1"] = r["t0"] + float(r["client_s"] or 0)
    return rows


def ok(r):
    return r["status"] == "200"


def table(rows, killed, step=60):
    print("  from kill   reqs  self_hosted  claude  errors  p50_s  max_s   (by request start)")
    buckets = {}
    for r in rows:
        buckets.setdefault(int((r["t0"] - killed) // step), []).append(r)
    for k in sorted(buckets):
        rs = buckets[k]
        good = [r for r in rs if ok(r)]
        lat = [float(r["client_s"]) for r in good]
        print(f"  {k * step:+6d}s {len(rs):8} {sum(r['served_by'] == 'self_hosted' for r in good):12} "
              f"{sum(r['served_by'] == 'anthropic' for r in good):7} {len(rs) - len(good):7} "
              f"{median(lat) if lat else float('nan'):6.2f} {max(lat) if lat else float('nan'):6.2f}")


def main(killed, ready, path, path_ts):
    rows, ts = load(path), load(path_ts)

    print("== Ordinary clients, minute by minute around the kill")
    table(rows, killed)
    inflight = [r for r in rows if r["t0"] < killed < r["t1"]]
    print(f"\n  in flight when the pod was deleted: {len(inflight)}")
    for r in inflight:
        print(f"    status {r['status'] or r['error']}, served_by {r['served_by'] or '-'}, "
              f"fallback_reason {r['fallback_reason'] or '-'}, waited {float(r['client_s']):.2f} s")
    back = [r for r in rows if ok(r) and r["served_by"] == "self_hosted" and r["t1"] > killed and r["t0"] > killed]
    if back:
        print(f"  first self-hosted answer after the kill: +{min(r['t1'] for r in back) - killed:.0f} s"
              + (f" (replacement Ready at +{ready - killed:.0f} s)" if ready else ""))

    print("\n== classification:TS client, minute by minute")
    table(ts, killed)
    ts_wait = [float(r["client_s"]) for r in ts if r["t1"] > killed and ok(r)]
    if ts_wait:
        print(f"  longest TS wait across the outage: {max(ts_wait):.0f} s")

    errors = [r for r in rows + ts if not ok(r)]
    ts_to_api = [r for r in ts if r["served_by"] == "anthropic"]
    print("\n== Gate")
    print(f"  client-visible errors:             {len(errors)}"
          + "".join(f"\n    {r['status'] or '-'} {r['error'][:100]}" for r in errors[:10]))
    print(f"  classification:TS sent to Claude:  {len(ts_to_api)}")
    verdict = "PASS" if not errors and not ts_to_api and rows and ts else "FAIL"
    print(f"  {verdict}: zero client-visible errors, and no classified request left the cluster"
          if verdict == "PASS" else f"  {verdict}")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    main(float(sys.argv[1]), float(sys.argv[2]), sys.argv[3], sys.argv[4])
