"""
First step when the farm runs on a server: ``python -m app.server_boot``.

A server has its own public address and nobody sits at it, so its settings come from environment variables instead of
the screen. This makes the farm's settings match them on every start, and clears what a previous run left behind (a
heartbeat of a process that no longer exists must not make the new hub think another one is running).

    MPT_PUBLIC_URL        the address people use (or RAILWAY_PUBLIC_DOMAIN, which Railway sets itself)
    MPT_NOTIFY_URL        webhook for alerts (ntfy.sh, Discord, Slack)
    MPT_TELEGRAM_TOKEN / MPT_TELEGRAM_CHAT   alerts to Telegram
    MPT_ADMIN_PASSWORD    the password of the admin screen (read by the screen, not here)
"""

from __future__ import annotations

import os
import sys

from app.services import farm
from app.utils import utils

HUB_PORT = 8765  # the hub listens only inside the container; the router in front of it is the public door


def apply(env=None) -> list[str]:
    """Make the farm's settings match the environment. Returns what it did, as plain lines."""
    env = os.environ if env is None else env
    done = []
    public = (env.get("MPT_PUBLIC_URL") or "").strip()
    if not public and env.get("RAILWAY_PUBLIC_DOMAIN"):
        public = f"https://{env['RAILWAY_PUBLIC_DOMAIN'].strip()}"
    changes = {"tunnel": "none", "port": HUB_PORT}  # a server has its own address: no tunnel
    if public:
        farm.set_public_url(public)
        done.append(f"public address {public}")
    else:
        done.append("no public address set: invitations will not have a usable link")
    if env.get("MPT_NOTIFY_URL"):
        changes["notify_url"] = env["MPT_NOTIFY_URL"].strip()
        done.append("alerts to a webhook")
    if env.get("MPT_TELEGRAM_TOKEN") and env.get("MPT_TELEGRAM_CHAT"):
        changes.update(notify_telegram_token=env["MPT_TELEGRAM_TOKEN"].strip(), notify_telegram_chat=env["MPT_TELEGRAM_CHAT"].strip())
        done.append("alerts to Telegram")
    farm.update_settings(**changes)
    for name in ("hub.json", "hub.stop"):  # leftovers of the previous container
        try:
            os.remove(os.path.join(utils.library_dir("farm"), name))
        except OSError:
            pass
    if not (env.get("MPT_ADMIN_PASSWORD") or "").strip():
        done.append("WARNING: no MPT_ADMIN_PASSWORD: the admin screen would be open to anyone")
    return done


def main() -> int:
    for line in apply():
        print(f"[boot] {line}", flush=True)
    if os.environ.get("MPT_REQUIRE_PASSWORD") == "1" and not os.environ.get("MPT_ADMIN_PASSWORD", "").strip():
        print("[boot] refusing to start: MPT_REQUIRE_PASSWORD=1 but MPT_ADMIN_PASSWORD is empty", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
