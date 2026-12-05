# ruff: noqa: E501
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, List, Optional


class WaitError(AssertionError):
    pass


def wait_until(
    fn: Callable[[], Any],
    timeout: float,
    interval: float,
    what: str,
    diagnose: Callable[[], str] = lambda: "",
    abort: Optional[Callable[[float], Optional[str]]] = None,
):
    """Poll fn until it returns something truthy and return it.

    On timeout, raise a WaitError saying what was awaited, the elapsed seconds, the last value fn returned and diagnose().
    abort(elapsed) may return a message to fail early, with the same details.
    """
    start = time.monotonic()
    last = None
    while True:
        last = fn()
        if last:
            return last
        elapsed = time.monotonic() - start
        reason = abort(elapsed) if abort else None
        if reason or elapsed >= timeout:
            head = reason or f"timed out waiting for {what}"
            raise WaitError(
                f"{head} (awaited: {what}; elapsed {elapsed:.0f} s of {timeout:.0f} s; last value: {last!r})\n{diagnose()}"
            )
        time.sleep(interval)


def _parse_api_datetime(value: str) -> datetime:
    """Parse an ISO datetime from the API (naive UTC, with or without microseconds) into a naive UTC datetime."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def engine_liveness_problems(
    cameras_payload: Any, camera_names: Iterable[str], now: datetime, max_age_s: float
) -> List[str]:
    """List what shows that the engine is not talking to the API for each named camera, [] when all is well.

    The engine PATCHes /cameras/heartbeat every 60 s (sets last_active_at) and /cameras/image on the first frame of each pose (sets last_image).
    `now` is a naive UTC datetime, like the ones the API returns.
    """
    by_name = {c.get("name"): c for c in cameras_payload}
    problems = []
    for name in camera_names:
        cam = by_name.get(name)
        if cam is None:
            problems.append(
                f"camera {name!r} is not in GET /cameras/ (present: {sorted(str(n) for n in by_name)})"
            )
            continue
        if not cam.get("last_image"):
            problems.append(
                f"camera {name!r}: last_image is {cam.get('last_image')!r}, the engine never uploaded a frame"
            )
        last_active = cam.get("last_active_at")
        if not last_active:
            problems.append(
                f"camera {name!r}: last_active_at is {last_active!r}, the engine never sent a heartbeat"
            )
            continue
        try:
            age = (now - _parse_api_datetime(last_active)).total_seconds()
        except ValueError:
            problems.append(
                f"camera {name!r}: last_active_at {last_active!r} is not an ISO datetime"
            )
            continue
        if age > max_age_s:
            problems.append(
                f"camera {name!r}: last_active_at {last_active} is {age:.0f} s old, more than {max_age_s:.0f} s"
            )
    return problems
