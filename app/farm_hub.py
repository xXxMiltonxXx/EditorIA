"""
The farm's hub as its own process: ``python -m app.farm_hub``.

It does not need the screen, and it keeps itself going: it serves the farm, keeps the tunnel up (restarting it when it
falls), tidies the disk, tells the admin what needs them, and writes a heartbeat so the screen can see it is alive. It
can be started with the launcher, at logon (``install_autostart``) or on a server: nothing in it is tied to one PC
being watched. Run it once: a second copy sees the first and leaves.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

from loguru import logger

from app.services import farm, farm_notify, farm_server, farm_tunnel
from app.utils import utils

BEAT_SECONDS = 10
STALE_SECONDS = 45
TASK_NAME = "MoneyPrinterFarm"


def managed() -> bool:
    """True when a server supervises the hub (the container starts it and restarts everything if it stops). The screen
    must not offer to switch it off or on: stopping the hub there would restart the whole container."""
    return os.environ.get("MPT_SERVER") == "1"


def _status_path() -> str:
    return os.path.join(utils.library_dir("farm"), "hub.json")


def _stop_path() -> str:
    return os.path.join(utils.library_dir("farm"), "hub.stop")


def status() -> dict:
    """What the hub says about itself, and whether it is alive (a recent heartbeat from a living process)."""
    try:
        with open(_status_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {"alive": False}
    alive = time.time() - data.get("beat", 0) < STALE_SECONDS and _process_alive(data.get("pid", 0))
    return dict(data, alive=alive)


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=15).stdout
            return str(pid) in out
        os.kill(pid, 0)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _write_status(**fields) -> None:
    data = {"pid": os.getpid(), "beat": time.time(), **fields}
    with open(f"{_status_path()}.tmp", "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    utils.replace_file(f"{_status_path()}.tmp", _status_path())


def start_detached() -> bool:
    """Start the hub in its own process, apart from the screen. False when one is already running."""
    if status()["alive"]:
        return False
    if os.path.isfile(_stop_path()):
        os.remove(_stop_path())
    flags = 0
    if sys.platform.startswith("win"):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    subprocess.Popen([sys.executable, "-m", "app.farm_hub"], cwd=utils.root_dir(), creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    return True


def stop() -> None:
    """Ask the hub to stop (it checks every few seconds)."""
    with open(_stop_path(), "w", encoding="utf-8") as handle:
        handle.write("stop")


def install_autostart() -> bool:
    """Start the hub every time this user logs in (a Windows scheduled task). Returns whether it was set."""
    command = f'"{sys.executable}" -m app.farm_hub'
    done = subprocess.run(["schtasks", "/Create", "/SC", "ONLOGON", "/TN", TASK_NAME, "/TR", command, "/F"],
                          capture_output=True, text=True, timeout=60, cwd=utils.root_dir())
    return done.returncode == 0


def remove_autostart() -> bool:
    return subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, timeout=60).returncode == 0


def autostart_installed() -> bool:
    try:
        return subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _keep_tunnel_up(port: int, notes: dict) -> None:
    """Make sure the tunnel the admin chose is up; restart it when it fell. Quick tunnels get a pause between tries
    (Cloudflare limits how often they can be made)."""
    rules = farm.settings()
    mode = rules["tunnel"]
    if mode == "none" or not farm_tunnel.find():
        return
    if mode == "named":
        if rules["tunnel_token"] and not farm_tunnel.named_alive():
            notes["tunnel"] = "named tunnel up" if farm_tunnel.start_named(rules["tunnel_token"]) else "the named tunnel did not connect"
        return
    if not farm_tunnel.address() and time.time() >= notes.get("quick_retry", 0):
        address = farm_tunnel.start(port)
        notes["tunnel"] = address or farm_tunnel.last_error() or "no tunnel"
        if not address:
            notes["quick_retry"] = time.time() + 120


def run(port: int | None = None, stop_event: threading.Event | None = None, beat: float = BEAT_SECONDS) -> None:
    """The hub's life: serve, keep the tunnel, tidy, notify, and say it is alive. Runs until told to stop."""
    if status()["alive"] and status().get("pid") != os.getpid():
        logger.info("the farm hub is already running")
        return
    stop_event = stop_event or threading.Event()
    port = port or int(farm.settings()["port"])
    notes: dict = {}
    last_clean = 0.0
    logger.info(f"farm hub starting on port {port}")
    try:
        while not stop_event.is_set() and not os.path.isfile(_stop_path()):
            if not farm_server.status()["running"]:
                started = farm_server.start(port)
                notes["server"] = "up" if started.get("running") else started.get("error", "could not start")
            _keep_tunnel_up(port, notes)
            try:
                farm_notify.scan()
                if time.time() - last_clean > 1800:
                    last_clean = time.time()
                    farm.cleanup()
            except Exception as exc:  # a failed tidy or message never takes the hub down
                logger.warning(f"farm hub housekeeping failed: {exc}")
            _write_status(port=port, address=farm.public_url(), tunnel=farm.settings()["tunnel"], notes=notes,
                          started=notes.setdefault("started", time.time()))
            stop_event.wait(beat)
    finally:
        farm_tunnel.stop()
        farm_tunnel.stop_named()
        farm_server.stop()
        if os.path.isfile(_stop_path()):
            os.remove(_stop_path())
        try:
            os.remove(_status_path())
        except OSError:
            pass
        logger.info("farm hub stopped")


def main() -> None:
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    run()


if __name__ == "__main__":
    main()
