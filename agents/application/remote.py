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
from pathlib import Path

DIR = Path(__file__).resolve().parents[2] / "remote-state"
SYNC_EVERY = 60.0        # seconds between downloads while the dashboard is open
RUN_MAX = 40 * 60        # an older RUNNING marker is left over from a crashed run
_lock = threading.RLock()
_status: dict = {"synced": None, "error": None, "tried": 0.0}


class RemoteError(Exception):
    """GitHub could not be reached, or refused the change."""


class RunInProgress(Exception):
    pass


def live() -> bool:
    return (DIR / "LIVE").exists()


def path(name: str) -> str:
    return str(DIR / name)


def _git(*args: str) -> None:
    try:
        r = subprocess.run(["git", "-C", str(DIR), *args], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RemoteError(f"git {args[0]}: {type(e).__name__}") from e
    if r.returncode:
        lines = (r.stderr or r.stdout).strip().splitlines()
        raise RemoteError(f"git {args[0]}: {lines[-1] if lines else 'failed'}")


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


def workflow_schedule(workflow: Path = DIR.parent / ".github/workflows/paper-run.yml") -> dict:
    """Run times from a cron line such as "17 8-22/2 * * *"."""
    for line in workflow.read_text().splitlines():
        if "cron:" in line:
            minute, hours = line.split('"')[1].split()[:2]
            span, step = hours.split("/")
            a, b = map(int, span.split("-"))
            return {"hours": list(range(a, b + 1, int(step))), "minute": int(minute)}
    return {"hours": [], "minute": 0}


