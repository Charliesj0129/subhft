"""Bounded real-thread race probe of StormGuard's atomic submit gate."""

from __future__ import annotations

import argparse
import contextlib
import os
import threading
import time

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk.storm_guard import StormGuard


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--races", type=int, default=10_000)
    args = parser.parse_args()
    if args.races < 1:
        parser.error("races must be positive")
    barrier = threading.Barrier(3)
    failures: list[str] = []
    accepted = 0
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.BUY, 10000, 1)
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        guard = StormGuard()

        def halt_worker() -> None:
            for _ in range(args.races):
                barrier.wait()
                guard.trigger_halt("race probe")
                barrier.wait()

        def submit_worker() -> None:
            nonlocal accepted
            for _ in range(args.races):
                barrier.wait()

                def submit() -> None:
                    nonlocal accepted
                    accepted += 1
                    if guard.state == StormGuardState.HALT:
                        failures.append("submitted under HALT lock")

                guard.check_and_submit(intent, submit)
                barrier.wait()

        threads = [threading.Thread(target=halt_worker), threading.Thread(target=submit_worker)]
        for thread in threads:
            thread.start()
        start = time.perf_counter()
        for _ in range(args.races):
            guard.state = StormGuardState.NORMAL
            barrier.wait()
            barrier.wait()
            if guard.state != StormGuardState.HALT or guard.validate(intent)[0]:
                failures.append("post-race HALT did not block")
        for thread in threads:
            thread.join()
        elapsed = time.perf_counter() - start
    print(f"races={args.races} failures={len(failures)} pre_halt_submissions={accepted} elapsed_s={elapsed:.3f}")
    print(f"linear_projection_1e9_hours={elapsed * 1_000_000_000 / args.races / 3600:.2f}")
    print("Two Python threads; single process, no broker, crash, or durable-file race.")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
