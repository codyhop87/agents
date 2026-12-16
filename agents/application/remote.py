"""Trade history kept on the `data` branch of a private GitHub repo.

Used only after `scripts/github/private-repo.sh switch`: GitHub then runs the agent
and this Mac just shows, sells and halts. remote-state/ is a clone of that branch.

A run puts a RUNNING marker on the branch before it trades, and every change is a
push git rejects if the branch has moved on. So a sale made here and a run there
can never both act on the same position.
"""
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DIR = Path(__file__).resolve().parents[2] / "remote-state"
SYNC_EVERY = 60.0        # seconds between downloads while the dashboard is open
RUN_MAX = 40 * 60        # an older RUNNING marker is left over from a crashed run
NUDGE_AFTER = 35         # minutes GitHub gets to start a window's run by itself
NUDGE_EVERY = 40 * 60    # seconds before asking again
_lock = threading.RLock()
_nudged = 0.0
_status: dict = {"synced": None, "error": None, "tried": 0.0}


class RemoteError(Exception):
    """GitHub could not be reached, or refused the change."""


class RunInProgress(Exception):
    pass


def live() -> bool:
    return (DIR / "LIVE").exists()


def path(name: str) -> str:
    return str(DIR / name)


def _git(*args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", str(DIR), *args], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RemoteError(f"git {args[0]}: {type(e).__name__}") from e
    if r.returncode:
        lines = (r.stderr or r.stdout).strip().splitlines()
        raise RemoteError(f"git {args[0]}: {lines[-1] if lines else 'failed'}")
    return r.stdout.strip()


def _pull() -> None:
    _status["tried"] = time.time()
    try:
        _git("fetch", "-q", "origin", "data")
        _git("reset", "-q", "--hard", "FETCH_HEAD")
    except RemoteError as e:
        _status["error"] = str(e)
        raise
    _status.update(synced=time.time(), error=None)


def refresh() -> None:
    """Download the latest history if it is due. Offline keeps the last copy."""
    with _lock:
        if time.time() - _status["tried"] >= SYNC_EVERY:
            try:
                _pull()
            except RemoteError:
                pass


def running() -> bool:
    try:
        return time.time() - float((DIR / "RUNNING").read_text()) < RUN_MAX
    except (OSError, ValueError):
        return False


def status() -> dict | None:
    return {"synced": _status["synced"], "error": _status["error"], "running": running()} if live() else None


def change(message: str, apply, during_run: bool = False):
    """Apply a change to the newest history and upload it. Nothing is kept unless
    the upload succeeds; if the branch moved meanwhile, start over from the new one."""
    with _lock:
        for attempt in range(3):
            _pull()
            if not live():
                raise RemoteError("GitHub is no longer running the agent")
            if not during_run and running():
                raise RunInProgress("a run is in progress on GitHub; try again in a few minutes")
            try:
                result = apply()
                _git("add", "-A")
                _git("-c", "user.name=paper-agent", "-c", "user.email=paper-agent@localhost",
                     "commit", "-q", "--allow-empty", "-m", message)
                _git("push", "-q", "origin", "HEAD:data")
                return result
            except BaseException as e:
                _git("reset", "-q", "--hard", "FETCH_HEAD")
                _git("clean", "-qfd")
                if not isinstance(e, RemoteError) or attempt == 2:
                    raise


def missed_window(now: datetime | None = None) -> bool:
    """True if GitHub should have run by now in this 2-hour window (see due.sh) but hasn't."""
    now = now or datetime.now(ZoneInfo("America/New_York"))
    if not live() or running() or now.hour < 8 or now.hour % 2 * 60 + now.minute < NUDGE_AFTER:
        return False
    try:
        last = (DIR / "LAST_WINDOW").read_text().strip()
    except OSError:
        last = ""
    return last != f"{now:%Y-%m-%d}/{now.hour // 2}"


def nudge(now: datetime | None = None) -> bool:
    """GitHub's timer often skips runs. If it missed this window, start one by pushing
    to the run-now branch. due.sh still decides there, so a window never runs twice."""
    global _nudged
    with _lock:
        refresh()
        if _status["error"] or not missed_window(now) or time.time() - _nudged < NUDGE_EVERY:
            return False
        _git("fetch", "-q", "origin", "main")
        commit = _git("-c", "user.name=paper-agent", "-c", "user.email=paper-agent@localhost",
                      "commit-tree", "FETCH_HEAD^{tree}", "-p", "FETCH_HEAD", "-m", "Run now")
        _git("push", "-qf", "origin", f"{commit}:refs/heads/run-now")
        _nudged = time.time()
        return True


def keep_nudging(every: float = 300) -> None:
    """Background loop for the dashboard service."""
    while True:
        try:
            if live() and nudge():
                print(f"{datetime.now():%Y-%m-%d %H:%M} GitHub missed a run; started it from here", flush=True)
        except Exception as e:  # offline, asleep, ...: try again later
            print(f"could not start a run on GitHub: {e}", flush=True)
        time.sleep(every)


def workflow_schedule(workflow: Path = DIR.parent / ".github/workflows/paper-run.yml") -> dict:
    """First try of each 2-hour window, from a cron line such as "17,47 8-23 * * *"."""
    for line in workflow.read_text().splitlines():
        if "cron:" in line:
            minute, hours = line.split('"')[1].split()[:2]
            a, b = map(int, hours.split("-"))
            return {"hours": list(range(a, b + 1, 2)), "minute": int(minute.split(",")[0])}
    return {"hours": [], "minute": 0}


