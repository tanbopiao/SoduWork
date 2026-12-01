"""Single-process background-loop guard.

Cluster deployments already supervise and restart failed loops (cluster_control.supervise).
Single-process deployments only logged a dead loop and waited for a human. This guard
brings the same self-healing: a loop that dies with an exception restarts after a capped
exponential backoff, and /healthz reports per-loop liveness so a stalled deployment is
seen on the health page instead of discovered by users. Loops that exit cleanly (for
example a batch worker disabled by configuration) are not restarted.
"""
import asyncio
import logging
import time

log = logging.getLogger("uvicorn.error")

_RESTART_BACKOFF_SECONDS = 30.0
_RESTART_BACKOFF_MAX = 300.0
# A loop restarted within this window still counts as degraded on the health page.
_DEGRADED_WINDOW_SECONDS = 600.0
# Loops that swallow their own errors (for example tick_loop) report each round through
# note_failure/note_success; this many consecutive reported failures degrade the loop.
_TICK_FAILURE_THRESHOLD = 3
# At this many consecutive restarts the guard escalates beyond the per-restart log line.
_RESTART_ALERT_THRESHOLD = 3

# name -> {"task", "factory", "restarts", "lastError", "lastErrorAt", "startedAt", "stopped", "down",
#          "consecutiveFailures", "lastTickError", "lastTickErrorAt"}
_loops: dict[str, dict] = {}


def _entry(name: str) -> dict:
    return _loops.setdefault(name, {
        "task": None, "factory": None, "restarts": 0, "lastError": None,
        "lastErrorAt": None, "startedAt": None, "stopped": False, "down": False,
        "consecutiveFailures": 0, "lastTickError": None, "lastTickErrorAt": None})


def note_failure(name: str, error: str) -> None:
    """Report one internally-handled round failure for a loop that never raises."""
    entry = _entry(name)
    entry["consecutiveFailures"] += 1
    entry["lastTickError"] = error
    entry["lastTickErrorAt"] = time.time()
    if entry["consecutiveFailures"] == _TICK_FAILURE_THRESHOLD:
        log.error("后台任务 %s 连续 %d 轮内部失败，健康页降级：最近错误 %s",
                  name, entry["consecutiveFailures"], error)
    elif entry["consecutiveFailures"] > _TICK_FAILURE_THRESHOLD:
        log.warning("后台任务 %s 连续 %d 轮内部失败：%s",
                    name, entry["consecutiveFailures"], error)


def note_success(name: str) -> None:
    """Report one internally-handled round success; clears the consecutive-failure count."""
    entry = _entry(name)
    entry["consecutiveFailures"] = 0


def spawn(factory, name: str) -> asyncio.Task:
    """Start a named background loop under the guard; restart it on uncaught failures."""
    entry = _entry(name)
    entry["factory"] = factory
    entry["stopped"] = False
    entry["task"] = asyncio.create_task(_run(entry, name), name=name)
    return entry["task"]


async def _run(entry: dict, name: str) -> None:
    entry["startedAt"] = time.time()
    entry["down"] = False
    try:
        await entry["factory"]()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001  A dead loop must come back on its own.
        delay = min(_RESTART_BACKOFF_SECONDS * (2 ** min(entry["restarts"], 10)),
                    _RESTART_BACKOFF_MAX)
        entry["restarts"] += 1
        entry["down"] = True
        entry["lastError"] = f"{type(exc).__name__}: {exc}"
        entry["lastErrorAt"] = time.time()
        log.error("后台任务 %s 异常退出，%.0f 秒后自动重启（第 %d 次）: %s: %s",
                  name, delay, entry["restarts"], type(exc).__name__, exc)
        if entry["restarts"] >= _RESTART_ALERT_THRESHOLD:
            log.error("后台任务 %s 已连续重启 %d 次，超过告警预算，自动重启未能恢复，请人工检查",
                      name, entry["restarts"])
        await asyncio.sleep(delay)
        if not entry["stopped"]:
            entry["task"] = asyncio.create_task(_run(entry, name), name=name)
    else:
        # A clean exit is intentional (e.g. feature disabled); record it, do not respawn.
        entry["stopped"] = True
        log.info("后台任务 %s 正常退出，不再重启", name)


def snapshot() -> dict:
    """Per-loop liveness for the health page, with an aggregate grade."""
    now = time.time()
    loops = {}
    for name, entry in _loops.items():
        restarted_recently = (entry["lastErrorAt"] is not None
                              and now - entry["lastErrorAt"] < _DEGRADED_WINDOW_SECONDS)
        tick_failing = entry["consecutiveFailures"] >= _TICK_FAILURE_THRESHOLD
        if entry["stopped"]:
            state = "stopped"
        elif entry["down"]:
            state = "restarting"
        elif restarted_recently or tick_failing:
            state = "degraded"
        else:
            state = "ok"
        loops[name] = {
            "state": state,
            "restarts": entry["restarts"],
            "lastError": entry["lastError"],
            "lastErrorAt": entry["lastErrorAt"],
            "startedAt": entry["startedAt"],
            "consecutiveFailures": entry["consecutiveFailures"],
            "lastTickError": entry["lastTickError"],
            "lastTickErrorAt": entry["lastTickErrorAt"],
        }
    states = [row["state"] for row in loops.values()]
    if "restarting" in states:
        grade = "failing"
    elif "degraded" in states:
        grade = "degraded"
    else:
        grade = "ok"
    return {"status": grade, "loops": loops}
