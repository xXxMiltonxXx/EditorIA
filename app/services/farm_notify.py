"""
Tell the admin what needs them, without them watching a screen.

A message goes to a phone or a chat when a job needs a person, when one fails, when the disk is nearly full, and
(if the admin wants) when an episode is delivered. Targets: any webhook (Discord, Slack, ntfy.sh, or a plain one) and
Telegram. Nothing here can break the farm: a message that cannot be sent is logged and dropped.
"""

from __future__ import annotations

import json
import os
import time

import requests
from loguru import logger

from app.services import farm
from app.utils import utils

LOW_DISK_BYTES = 5 * 1024 ** 3


def _post(url: str, **kwargs) -> bool:
    try:
        answer = requests.post(url, timeout=15, **kwargs)
        return answer.status_code < 300
    except requests.RequestException as exc:
        logger.warning(f"farm notification failed: {type(exc).__name__}")  # the address holds a secret: never log it
        return False


def send(text: str, title: str = "Granja de clips") -> bool:
    """Send one message to every target the admin set. True when at least one took it."""
    rules = farm.settings()
    sent = False
    url = rules["notify_url"]
    if url:
        if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
            sent = _post(url, json={"content": f"**{title}**\n{text}"[:1900]}) or sent
        elif "hooks.slack.com" in url:
            sent = _post(url, json={"text": f"*{title}*\n{text}"}) or sent
        elif "ntfy" in url:
            sent = _post(url, data=text.encode("utf-8"), headers={"Title": title.encode("ascii", "ignore").decode()}) or sent
        else:
            sent = _post(url, json={"title": title, "text": text}) or sent
    if rules["notify_telegram_token"] and rules["notify_telegram_chat"]:
        sent = _post(f"https://api.telegram.org/bot{rules['notify_telegram_token']}/sendMessage",
                     data={"chat_id": rules["notify_telegram_chat"], "text": f"{title}\n{text}"}) or sent
    return sent


def configured() -> bool:
    rules = farm.settings()
    return bool(rules["notify_url"] or (rules["notify_telegram_token"] and rules["notify_telegram_chat"]))


def _memory_path() -> str:
    return os.path.join(utils.library_dir("farm"), "notified.json")


def _remembered() -> dict:
    try:
        with open(_memory_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def scan() -> list[str]:
    """Look at the queue and send a message for each thing that changed since the last look. Returns the messages.

    Each event is sent once: what was already told is remembered, so a restart of the hub repeats nothing.
    """
    rules = farm.settings()
    known, events = _remembered(), []
    for job in farm.list_jobs():
        what = (job["title"] or job.get("idea") or "")[:60]
        if job["state"] == farm.HUMAN:
            key, text = f"human:{job['attempts']}:{job['note']}", f"Needs a person: {what}. {job['note']}"
        elif job["state"] == farm.FAILED:
            key, text = f"failed:{job['attempts']}:{job['note']}", f"Failed: {what}. {job['note']}"
        elif job["state"] == farm.DONE and rules["notify_on_done"] and job.get("kind") == "episode":
            flags = f" ({len(job['flags'])} warnings)" if job.get("flags") else ""
            key, text = f"done:{job.get('clip')}:{job.get('size')}", f"Delivered by {job['worker']}: {what}{flags}"
        else:
            continue
        if known.get(job["id"]) != key:
            events.append(text)
            known[job["id"]] = key
    free = farm.storage()["free"]
    today = time.strftime("%Y-%m-%d")
    if free < LOW_DISK_BYTES and known.get("_disk") != today:
        events.append(f"The disk is nearly full: {free / 1024 ** 3:.1f} GB free. New uploads will be refused below 2 GB.")
        known["_disk"] = today
    if events:
        with open(_memory_path(), "w", encoding="utf-8") as handle:
            json.dump(known, handle)
        if configured():
            send("\n".join(events))
    return events
