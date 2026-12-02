"""
A public address for the farm without opening any port: a Cloudflare quick tunnel.

The admin's computer connects OUT to Cloudflare and gets an https address; the other people open that address.
It needs the free ``cloudflared`` program. Without it the admin can still type a permanent address (their own
domain or tunnel) in the farm screen. A quick tunnel's address changes every time it starts, so people invited
under the old address must be invited again; a permanent address does not have that problem.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time

from loguru import logger

from app.services import farm

_ADDRESS = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_state: dict = {"process": None, "address": "", "log": []}
_lock = threading.Lock()
INSTALL_HELP = "winget install Cloudflare.cloudflared"


def find() -> str:
    """Where cloudflared is, or "" when it is not installed."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
        for relative in ("cloudflared/cloudflared.exe", "Microsoft/WinGet/Links/cloudflared.exe"):
            candidate = os.path.join(base or "", relative)
            if base and os.path.isfile(candidate):
                return candidate
    return ""


def parse_address(line: str) -> str:
    """The tunnel's address in a line of cloudflared's output ("" when the line has none)."""
    found = _ADDRESS.search(line or "")
    return found.group(0) if found else ""


def last_error() -> str:
    """Why the last tunnel did not come up, in the program's own words ("" when it did or nothing was tried)."""
    with _lock:
        lines = [line for line in _state["log"] if re.search(r"ERR|error|rate|limit|fail|429|1015", line, re.IGNORECASE)]
    return re.sub(r"^\S+\s+(ERR|INF)\s+", "", lines[-1]).strip()[:300] if lines else ""


def address() -> str:
    with _lock:
        process = _state["process"]
        return _state["address"] if process and process.poll() is None else ""


def start(port: int, wait: float = 40.0) -> str:
    """Open a quick tunnel to the farm and use its address. Returns the address ("" if it did not come up)."""
    program = find()
    if not program:
        return ""
    with _lock:
        if _state["process"] and _state["process"].poll() is None:
            return _state["address"]
        process = subprocess.Popen(
            [program, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _state.update(process=process, address="", log=[])

    def read() -> None:
        for line in process.stdout:  # the address appears in the first lines
            with _lock:
                _state["log"] = (_state["log"] + [line.strip()])[-12:]
            found = parse_address(line)
            if found:
                with _lock:
                    _state["address"] = found
                farm.set_public_url(found)
                logger.info("farm tunnel is up")
    threading.Thread(target=read, name="farm-tunnel", daemon=True).start()
    deadline = time.time() + wait
    while time.time() < deadline and not _state["address"] and process.poll() is None:
        time.sleep(0.2)
    if not _state["address"]:
        stop()  # a tunnel that never came up must not be left running
    return _state["address"]


def stop() -> None:
    with _lock:
        process = _state["process"]
        _state.update(process=None, address="")
    if process and process.poll() is None:
        process.terminate()


# --- a fixed address: a named tunnel -------------------------------------------------------------------------------
# With a free Cloudflare account the admin makes a tunnel once and gets a token; its public name (for example
# https://granja.midominio.com) is set in Cloudflare and typed in the farm's settings. The address then never changes,
# so invitations never break. The token is passed to the program through the environment, never on its command line.

_named: dict = {"process": None}


def named_alive() -> bool:
    with _lock:
        process = _named["process"]
        return bool(process and process.poll() is None)


def start_named(token: str, wait: float = 40.0) -> bool:
    """Run the named tunnel. True once it says it has connected."""
    program = find()
    if not program or not token:
        return False
    with _lock:
        if _named["process"] and _named["process"].poll() is None:
            return True
        env = dict(os.environ, TUNNEL_TOKEN=token)
        process = subprocess.Popen([program, "tunnel", "--no-autoupdate", "run"], env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="ignore",
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _named["process"] = process
        _state["log"] = []
    connected = threading.Event()

    def read() -> None:
        for line in process.stdout:
            with _lock:
                _state["log"] = (_state["log"] + [line.strip()])[-12:]
            if "Registered tunnel connection" in line or "Connection registered" in line:
                connected.set()
    threading.Thread(target=read, name="farm-named-tunnel", daemon=True).start()
    ok = connected.wait(wait)
    if not ok:
        stop_named()
    return ok


def stop_named() -> None:
    with _lock:
        process = _named["process"]
        _named["process"] = None
    if process and process.poll() is None:
        process.terminate()
