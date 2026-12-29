"""Compare account and task persistence using isolated synthetic datasets."""
import argparse
import math
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from store import Store


def benchmark(backend, accounts, tasks, updates):
    with tempfile.TemporaryDirectory(prefix="muse2api-storage-bench-") as home:
        cfg = Config(base_dir=home, profile_root=home, storage_backend=backend, max_tasks=0)
        cfg.ensure_dirs()
        store = Store(cfg)
        account_ids = [store.add_account({"hatch_sess": f"synthetic-{i}"}, f"Account {i}")["id"]
                       for i in range(accounts)]
        task_ids = [store.create_task("image", f"Synthetic task {i}")["id"] for i in range(tasks)]
        samples = []
        started = time.perf_counter()
        for i in range(updates):
            begin = time.perf_counter()
            store.update_account(account_ids[i % accounts], note=f"Synthetic update {i}")
            store.update_task(task_ids[i % tasks], status="completed", result={"fixture": i})
            samples.append((time.perf_counter() - begin) * 1000)
        elapsed = time.perf_counter() - started
        reopened = Store(cfg)
        assert len(reopened.accounts) == accounts and len(reopened.tasks) == tasks
        assert reopened.get_account(account_ids[(updates - 1) % accounts])["note"] == f"Synthetic update {updates - 1}"
        assert reopened.tasks[task_ids[(updates - 1) % tasks]]["result"] == {"fixture": updates - 1}
        return elapsed, samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=int, default=128)
    parser.add_argument("--tasks", type=int, default=256)
    parser.add_argument("--updates", type=int, default=300, help="Account+task update pairs per run")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if min(args.accounts, args.tasks, args.updates, args.rounds) < 1:
        parser.error("all counts must be positive")
    results = {"json": [], "sqlite": []}
    for i in range(args.rounds):
        order = ("json", "sqlite") if i % 2 == 0 else ("sqlite", "json")
        for backend in order:
            elapsed, samples = benchmark(backend, args.accounts, args.tasks, args.updates)
            results[backend].append((elapsed, samples))
            print(f"round={i + 1} backend={backend} elapsed={elapsed:.3f}s", flush=True)
    print(f"accounts={args.accounts} tasks={args.tasks} pairs_per_round={args.updates} rounds={args.rounds}")
    for backend, runs in results.items():
        elapsed = statistics.median(run[0] for run in runs)
        samples = sorted(value for run in runs for value in run[1])
        p95 = samples[math.ceil(len(samples) * 0.95) - 1]
        print(f"{backend}: median={elapsed:.3f}s, {2 * args.updates / elapsed:.1f} writes/s, pair_p95={p95:.2f}ms")
    ratio = statistics.median(r[0] for r in results["json"]) / statistics.median(r[0] for r in results["sqlite"])
    print(f"JSON/SQLite median duration ratio: {ratio:.2f}x")


if __name__ == "__main__":
    main()
