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

# name -> {"task", "factory", "restarts", "lastError", "lastErrorAt", "startedAt", "stopped", "down"}
_loops: dict[str, dict] = {}


def spawn(factory, name: str) -> asyncio.Task:
    """Start a named background loop under the guard; restart it on uncaught failures."""
    entry = _loops.setdefault(name, {
        "task": None, "factory": factory, "restarts": 0, "lastError": None,
        "lastErrorAt": None, "startedAt": None, "stopped": False, "down": False})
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
        task = entry["task"]
        restarted_recently = (entry["lastErrorAt"] is not None
                              and now - entry["lastErrorAt"] < _DEGRADED_WINDOW_SECONDS)
        if entry["stopped"]:
            state = "stopped"
        elif entry["down"]:
            state = "restarting"
        elif restarted_recently:
            state = "degraded"
        else:
            state = "ok"
        loops[name] = {
            "state": state,
            "restarts": entry["restarts"],
            "lastError": entry["lastError"],
            "lastErrorAt": entry["lastErrorAt"],
            "startedAt": entry["startedAt"],
        }
    states = [row["state"] for row in loops.values()]
    if "restarting" in states:
        grade = "failing"
    elif "degraded" in states:
        grade = "degraded"
    else:
        grade = "ok"
    return {"status": grade, "loops": loops}
