"""Background jobs for long work (writing, drawing, training, transcribing).

A job runs in a thread and reports its progress; the page shows it in a small
block that polls only while a job is running. Jobs are shared across reruns
and sessions, so a reload does not lose a running job, and starting the same
job twice is refused (a double click never pays twice).
"""

from __future__ import annotations

import html
import threading
import time

import streamlit as st

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def job(key: str) -> dict:
    with _jobs_lock:
        return dict(_jobs.get(key, {}))


def start_job(key: str, label: str, work) -> bool:
    """Run ``work(report)`` in a thread. False if that job is already running."""
    with _jobs_lock:
        if _jobs.get(key, {}).get("state") == "running":
            return False
        _jobs[key] = {"state": "running", "label": label, "progress": 0.0, "started": time.time(),
                      "revision": 0}

    def report(progress: float, message: str = "") -> None:
        with _jobs_lock:
            _jobs[key].update(progress=float(progress), message=message)

    def run():
        try:
            result = work(report)
            with _jobs_lock:
                _jobs[key].update(state="done", progress=1.0, result=result, finished=time.time())
        except Exception as exc:  # shown to the user as is; no secrets in these messages
            with _jobs_lock:
                _jobs[key].update(state="failed", error=str(exc), finished=time.time())

    threading.Thread(target=run, name=f"job-{key}", daemon=True).start()
    return True


def note(key: str, **fields) -> None:
    """Attach something the page should see before the job ends (e.g. the new story's id)."""
    with _jobs_lock:
        if key in _jobs:
            _jobs[key].update(fields)
            _jobs[key]["revision"] = _jobs[key].get("revision", 0) + 1


def forget(key: str) -> None:
    """Drop a finished job (its result was used or discarded). A running job is kept."""
    with _jobs_lock:
        if _jobs.get(key, {}).get("state") != "running":
            _jobs.pop(key, None)


def running() -> dict[str, dict]:
    """Every job that is running now, by key."""
    with _jobs_lock:
        return {key: dict(item) for key, item in _jobs.items() if item.get("state") == "running"}


def any_running(prefix: str) -> bool:
    with _jobs_lock:
        return any(k.startswith(prefix) and v.get("state") == "running" for k, v in _jobs.items())


def _revision(prefix: str) -> int:
    with _jobs_lock:
        return sum(v.get("revision", 0) for k, v in _jobs.items() if k.startswith(prefix))


@st.fragment(run_every="2s")
def _poll_jobs(prefix: str, tr) -> None:
    show_jobs(prefix, tr)
    seen_key = f"jobs-revision-{prefix}"
    revision = _revision(prefix)
    changed = st.session_state.get(seen_key, 0) != revision
    st.session_state[seen_key] = revision
    if changed or not any_running(prefix):
        st.rerun(scope="app")


def show_jobs(prefix: str, tr) -> None:
    with _jobs_lock:
        jobs = {k: dict(v) for k, v in _jobs.items() if k.startswith(prefix)}
    for key, item in jobs.items():
        if item.get("state") == "running":
            # Long work must look alive: a spinner, what it is doing and the seconds it has taken.
            seconds = int(time.time() - item.get("started", time.time()))
            clock = f"{seconds // 60}:{seconds % 60:02d}"
            detail = " · ".join(part for part in (str(item.get("message") or "").strip(), clock) if part)
            st.markdown(
                f'<div class="mpt-job"><i></i><div><b>{html.escape(str(item.get("label") or ""))}</b>'
                f'<span>{html.escape(detail)}</span></div></div>', unsafe_allow_html=True)
            st.progress(min(1.0, item.get("progress", 0.0)))
        elif item.get("state") == "failed" and not st.session_state.get(f"seen-{key}-{item.get('finished')}"):
            st.error(f"{item.get('label')}: {item.get('error')}")
            if st.button(tr("Story Dismiss"), key=f"dismiss-{key}"):
                st.session_state[f"seen-{key}-{item.get('finished')}"] = True
                st.rerun()


def render_jobs(prefix: str, tr) -> None:
    """The status block of the jobs under ``prefix``; it polls only while one runs."""
    if any_running(prefix):
        st.session_state.setdefault(f"jobs-revision-{prefix}", _revision(prefix))
        _poll_jobs(prefix, tr)
    else:
        show_jobs(prefix, tr)
