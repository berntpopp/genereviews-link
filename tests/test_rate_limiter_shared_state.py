"""Regression tests for distributed rate-limit shared state handling."""

from __future__ import annotations

import asyncio
import fcntl
import threading
import time
from pathlib import Path

import pytest

from genereview_link.api import client_manager as client_manager_module
from genereview_link.api.client_manager import DistributedRateLimiter


@pytest.mark.asyncio
async def test_distributed_rate_limiter_creates_parent_and_persists_timestamp(
    tmp_path: Path,
) -> None:
    state = tmp_path / "nested" / "rate-limit.state"
    limiter = DistributedRateLimiter(
        requests_per_second=1000.0,
        shared_state_file=str(state),
    )

    await limiter.wait_if_needed()

    assert limiter.shared_state_file == str(state)
    assert state.exists()
    assert float(state.read_text().strip()) > 0.0


def test_distributed_rate_limiter_probe_does_not_rewrite_live_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "rate-limit.state"
    state.write_text("123.456")
    attempted_writes: list[float] = []

    def fail_on_live_write(self: DistributedRateLimiter, timestamp: float) -> None:
        attempted_writes.append(timestamp)
        raise AssertionError("probe rewrote live shared state")

    monkeypatch.setattr(
        DistributedRateLimiter,
        "_write_shared_state",
        fail_on_live_write,
    )

    limiter = DistributedRateLimiter(
        requests_per_second=1000.0,
        shared_state_file=str(state),
    )

    assert limiter.shared_state_file == str(state)
    assert state.read_text() == "123.456"
    assert attempted_writes == []


@pytest.mark.asyncio
async def test_distributed_rate_limiter_disables_unwritable_state_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "missing-parent" / "rate-limit.state"

    def probe_denied(self: DistributedRateLimiter) -> None:
        raise PermissionError(13, "Permission denied", self.shared_state_file)

    monkeypatch.setattr(
        DistributedRateLimiter,
        "_probe_shared_state_file",
        probe_denied,
        raising=False,
    )
    captured_warnings: list[tuple[str, dict[str, object]]] = []

    def capture_warning(event: str, **kwargs: object) -> None:
        captured_warnings.append((event, kwargs))

    monkeypatch.setattr(client_manager_module.logger, "warning", capture_warning)

    limiter = DistributedRateLimiter(
        requests_per_second=1000.0,
        shared_state_file=str(state),
    )
    await limiter.wait_if_needed()
    await limiter.wait_if_needed()

    disabled_warnings = [
        warning
        for warning in captured_warnings
        if warning[0] == "Distributed rate limiting shared state disabled"
    ]
    assert len(disabled_warnings) == 1
    assert limiter.shared_state_file is None
    assert limiter._local_last_request > 0.0
    assert all(
        not event.startswith("Failed to write shared state") for event, _ in captured_warnings
    )


def test_concurrent_callers_do_not_deadlock_event_loop(tmp_path: Path) -> None:
    """Concurrent wait_if_needed callers must not wedge the single event loop.

    Regression: wait_if_needed awaits asyncio.sleep while holding self._lock. If
    that lock is a threading.Lock, a second concurrent caller blocks the only
    event-loop thread in .acquire() while the holder can never be resumed to
    release it -> permanent deadlock at 0% CPU (every request, incl. /health,
    hangs). With an asyncio.Lock contenders yield cooperatively and all complete.

    Run inside a worker thread so the bug fails this test cleanly (the main
    thread's join times out) instead of hanging the suite on the frozen loop.
    """
    state = tmp_path / "rate-limit.state"
    done = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        async def run() -> None:
            limiter = DistributedRateLimiter(
                requests_per_second=20.0,  # delay=0.05s, so later calls must sleep
                shared_state_file=str(state),
            )
            # Prime the state so the concurrent batch below must await
            # asyncio.sleep (the deadlock trigger) while contending for the lock.
            await limiter.wait_if_needed()
            await asyncio.gather(*(limiter.wait_if_needed() for _ in range(10)))

        try:
            asyncio.run(run())
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    threading.Thread(target=worker, daemon=True).start()
    finished = done.wait(timeout=10.0)

    assert finished, (
        "wait_if_needed deadlocked the event loop — a sync lock is held across "
        "an await (use asyncio.Lock, not threading.Lock)"
    )
    assert not errors, f"wait_if_needed raised under concurrency: {errors!r}"


@pytest.mark.asyncio
async def test_shared_state_serializes_concurrent_limiters_without_sleeping_under_flock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent DistributedRateLimiter instances reserve non-overlapping slots
    and release flock before awaiting asyncio.sleep."""
    state = tmp_path / "rate-limit.state"

    # Part 1: single sleeping caller must NOT hold flock while awaiting asyncio.sleep.
    single = DistributedRateLimiter(requests_per_second=20.0, shared_state_file=str(state))
    lock_unlocked_during_sleep: list[bool] = []
    real_sleep = asyncio.sleep

    async def _checking_sleep(delay: float) -> None:
        with open(state, "a+", encoding="utf-8") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_unlocked_during_sleep.append(True)
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            except BlockingIOError:
                lock_unlocked_during_sleep.append(False)
        await real_sleep(delay)

    monkeypatch.setattr(client_manager_module.asyncio, "sleep", _checking_sleep)
    await single.wait_if_needed()
    await single.wait_if_needed()
    assert lock_unlocked_during_sleep == [True], "flock was held across asyncio.sleep!"

    # Part 2: 5 concurrent limiters sharing a fresh state file at 50 rps take >= 80ms.
    monkeypatch.setattr(client_manager_module.asyncio, "sleep", real_sleep)
    state2 = tmp_path / "rate-limit-concurrent.state"
    limiters = [
        DistributedRateLimiter(requests_per_second=50.0, shared_state_file=str(state2))
        for _ in range(5)
    ]
    start = time.monotonic()
    await asyncio.gather(*(limiter.wait_if_needed() for limiter in limiters))
    elapsed = time.monotonic() - start
    assert elapsed >= 0.08


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_value", ["1e12", "inf", "-inf", "nan"])
async def test_shared_state_clamps_corrupted_future_or_nonfinite_timestamp(
    tmp_path: Path,
    corrupt_value: str,
) -> None:
    """Corrupted future/non-finite timestamps in the shared state file recover immediately."""
    state = tmp_path / f"rate-limit-{corrupt_value}.state"
    state.write_text(corrupt_value, encoding="utf-8")
    limiter = DistributedRateLimiter(requests_per_second=10.0, shared_state_file=str(state))

    before = time.time()
    wait_time = limiter._reserve_shared_slot(str(state))
    after = time.time()

    assert wait_time == 0.0
    persisted = float(state.read_text(encoding="utf-8").strip())
    assert before <= persisted <= after + limiter.delay + 1.0
