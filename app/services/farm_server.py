"""
The farm's door: an MCP server over HTTP, the two file routes a worker needs, and the page a new person opens.

Workers are agents on other people's computers, on any network. They only ever connect OUT to this address
(usually a tunnel to the admin's computer), so nobody has to open ports. Each person has their own key,
handed out through a one-use invitation link, and the admin can take it away. Files move over links that
belong to one job and one person, so the worker's agent runs two plain commands and needs no setup.
Nothing is served without a valid key or link. The server starts only when the admin turns it on.
"""

from __future__ import annotations

import html
import json
import os
import socket
import tempfile
import threading
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from loguru import logger

from app.services import farm

DEFAULT_PORT = 8765
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
_state: dict = {"server": None, "thread": None, "port": 0, "error": ""}
_guard = threading.Lock()

INSTRUCTIONS = """\
You are a worker of a video farm and the person who owns this computer has agreed to lend it. Take one shot at a \
time with farm_claim_job and make its clip with the subscription you are signed in to, in your own browser. \
Send the clip back with the command the job gives you, then take the next shot, until nothing is waiting. \
If a check, a captcha, a login, a limit or any other block appears, stop: call farm_report with outcome \
needs_human and say what you saw. Never try to get around it, and never use any account but this person's own. \
If the clip came out wrong (other faces, no voice, wrong language), call farm_report with bad_result."""

TOOLS = [
    {"name": "farm_claim_job",
     "description": "Take the next shot of the farm. Returns what to make and exactly how to send the clip back, "
                    "or says nothing is waiting.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "farm_heartbeat",
     "description": "Say you are still working on a job, so it is not given to someone else. Call it about every 5 minutes.",
     "inputSchema": {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
    {"name": "farm_report",
     "description": "Say you could not deliver a job. needs_human: a check, login or limit needs a person. "
                    "bad_result: the clip came out wrong and the shot should be tried again. cannot_do: it cannot be made.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": {"type": "string"},
         "outcome": {"type": "string", "enum": ["needs_human", "bad_result", "cannot_do"]},
         "reason": {"type": "string", "description": "What you saw, in a sentence."}},
         "required": ["job_id", "outcome"]}},
    {"name": "farm_finish_episode",
     "description": "After sending the finished video of an episode job: give it a title and say in two or three sentences "
                    "what happens in it. The channel remembers it so the next episodes continue from it.",
     "inputSchema": {"type": "object", "properties": {
         "job_id": {"type": "string"}, "title": {"type": "string"}, "summary": {"type": "string"},
         "credits": {"type": "string", "description": "Where the music and effects came from (names, links, licences), if you chose them yourself."}},
         "required": ["job_id", "title", "summary"]}},
    {"name": "farm_status",
     "description": "How many shots wait, are being made, are done or need a person.",
     "inputSchema": {"type": "object", "properties": {}}},
]

SEND_PY = '"""Sends a big file to the farm in parts and goes on where it stopped if the connection drops.\nUsage: python send.py FILE "UPLOAD_LINK"      (standard library only)"""\nimport json\nimport os\nimport sys\nimport time\nimport urllib.error\nimport urllib.request\n\nPART = int(os.environ.get("FARM_PART_MB", "48")) * 1024 * 1024\n\n\ndef open_url(url, data=None):\n    request = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")\n    if data is not None:\n        request.add_header("Content-Type", "application/octet-stream")\n    return urllib.request.urlopen(request, timeout=600)\n\n\ndef main():\n    if len(sys.argv) != 3:\n        print(\'usage: python send.py FILE "UPLOAD_LINK"\')\n        return 2\n    path, link = sys.argv[1], sys.argv[2]\n    total = os.path.getsize(path)\n    base, _, query = link.partition("?")\n\n    def have():\n        try:\n            with open_url(base + "/status?" + query) as answer:\n                return int(json.load(answer).get("received", 0))\n        except Exception:\n            return 0\n\n    offset = have()\n    if offset >= total:\n        offset = 0\n    failures = 0\n    with open(path, "rb") as handle:\n        while offset < total:\n            handle.seek(offset)\n            data = handle.read(PART)\n            try:\n                with open_url(f"{base}?{query}&offset={offset}&total={total}", data) as answer:\n                    result = json.load(answer)\n            except urllib.error.HTTPError as error:\n                body = json.loads(error.read() or b"{}")\n                if error.code == 409:  # out of step: go on from where the app says\n                    offset = int(body.get("received", 0))\n                    continue\n                print("REFUSED:", body.get("reason", error.code))\n                return 1\n            except Exception as error:  # the connection dropped: wait, ask where we are, go on\n                failures += 1\n                if failures > 12:\n                    print("GAVE UP:", error)\n                    return 1\n                time.sleep(min(60, 3 * failures))\n                offset = have()\n                continue\n            failures = 0\n            offset += len(data)\n            print(f"sent {offset * 100 // total}%", flush=True)\n            if result.get("done"):\n                print("OK", result.get("state", ""), "warnings:", "; ".join(result.get("warnings") or []) or "none")\n                return 0\n    print("OK")\n    return 0\n\n\nsys.exit(main())\n'

ASK_THE_AGENT = (
    "Usa la herramienta farm_claim_job de MCP para tomar una toma de la granja, hazla con mi suscripción en mi "
    "navegador siguiendo sus pasos, súbela con el comando que te da y pide la siguiente. Repite hasta que no quede "
    "nada. Si aparece una verificación, un captcha, un inicio de sesión o un límite, detente y avisa con "
    "farm_report (needs_human); no intentes saltártelo."
)


def local_address() -> str:
    """This computer's address on its own network (only useful for computers on that same network)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))  # nothing is sent: it only picks the network card
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def base_url(request: Request | None = None) -> str:
    """The address workers use. The one the admin set (a tunnel or a domain) wins over what the request says."""
    configured = farm.public_url()
    if configured or request is None:
        return configured
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{scheme}://{request.headers.get('host') or request.url.netloc}"


def _who(request: Request) -> str | None:
    """The person behind a request, from their personal key."""
    header = request.headers.get("authorization", "")
    return farm.worker_for_key(header[7:].strip()) if header.lower().startswith("bearer ") else None


def _who_for_job(request: Request, job_id: str) -> str | None:
    """The person: by their key, or by the link of this very job (``?t=``)."""
    name = _who(request)
    if name:
        return name
    link = request.query_params.get("t", "")
    worker = request.query_params.get("w", "")
    return worker if worker and farm.link_owner(job_id, link, worker) and farm.worker_for_key_exists(worker) else None


def _episode_for_worker(job: dict, worker: str, base: str) -> dict:
    """An episode job as a worker reads it: the whole video is theirs to make, on their own computer, their own way."""
    link = f"t={farm.sign_link(job['id'], worker)}&w={worker}"
    photos = [{"who": item["name"], "file": name,
               "download": f'curl.exe -s -o "{name}" "{base}/farm/asset/{job["id"]}/{number}/{index}?{link}"'}
              for number, item in enumerate(job["references"]) for index, name in enumerate(item["files"])]
    files = [{"role": item["role"], "file": item["name"],
              "download": f'curl.exe -s -o "{item["name"]}" "{base}/farm/file/{job["id"]}/{number}?{link}"'}
             for number, item in enumerate(job["attachments"])]
    tool = f'curl.exe -s -o send.py "{base}/farm/tool/send.py"'
    upload = f"{base}/farm/upload/{job['id']}?{link}"
    music = {
        "attached": "Use the music the admin attached as the soundtrack.",
        "find": "No music was given: choose it yourself with your own tools or any royalty-free source, fit it to the video, "
                "and say where it came from when you finish (credits).",
        "none": "No music: voices and natural sound only.",
    }[job.get("music") or "find"]
    brief = {
        "job_id": job["id"], "kind": "episode", "idea": job["idea"],
        "mission": "Make this whole video on this computer, with this person's own subscriptions and tools, in the way you judge "
                   "best: script, clips, voices, music and effects, subtitles, editing, thumbnail. This app only keeps and checks the "
                   "result: do not ask it to write or render anything. Use judgement: if the brief is ambiguous, pick the most sensible "
                   "reading and say what you assumed when you finish.",
        "writer_instructions": job["writer_instructions"],
        "seconds": job["seconds"], "aspect": job["aspect"], "language": job["language"], "style": job["style"],
        "who_speaks": "the characters, inside their clips" if job["speech"] == "characters" else "a narrator",
        "admin_notes": job.get("notes") or "(none)", "reference_links": job.get("links") or [],
        "music": music, "reference_photos": photos, "attached_files": files,
        "attached_files_note": "reference_video: watch and analyse it (hook, structure, pacing, cuts, music, subtitles, thumbnail), "
                               "then make a NEW video in that spirit; never copy it. music/sfx: use them. thumbnail_reference: "
                               "match its look. subtitles_style, logo, other: apply as they make sense.",
        "send_the_video": f'{tool} && python send.py final.mp4 "{upload}&kind=video"',
        "send_the_thumbnail": f'{tool} && python send.py thumbnail.jpg "{upload}&kind=thumbnail"',
        "if_python_is_missing": f'curl.exe -s -X POST -H "Content-Type: application/octet-stream" --data-binary "@final.mp4" "{upload}&kind=video"  (small files only)',
        "after_sending": "The answer says OK, and lists warnings if the video differs from the brief (length, sound, shape, resolution). "
                         "A warning does not refuse the video: if you agree it is a real problem, fix it and send again; if it is a choice, say so in the summary.",
        "the_app_checks": "only that the file is a video of at least 3 seconds. Everything else is yours to judge.",
        "steps": [
            "Download the reference photos and attached files with the commands above, and open any reference_links.",
            "Write the script following writer_instructions, shaped by admin_notes.",
            "Make the clips with the character photos as references, keeping faces and voices the same in every shot.",
            "Edit: voices, music (see music), effects, subtitles. The finished video is a file called final.mp4.",
            "Send it with send_the_video, then a thumbnail with send_the_thumbnail.",
            "Call farm_finish_episode with a title, two or three sentences about what happens, and credits for any music or effects you chose.",
            "If anything blocks you (check, captcha, login, limit): call farm_report with needs_human and stop.",
        ],
    }
    revision = job.get("revision")
    if revision:
        previous = job.get("previous") or {}
        brief["revision"] = {
            "what": revision["what"], "change_requested": revision["note"],
            "previous_video": (f'curl.exe -s -o previous.mp4 "{base}/farm/result/{job["id"]}/clip?{link}"' if previous.get("clip") else ""),
            "previous_thumbnail": (f'curl.exe -s -o previous_thumbnail "{base}/farm/result/{job["id"]}/thumbnail?{link}"' if previous.get("thumbnail") else ""),
        }
        brief["mission"] = ("The admin asked for a CHANGE to an episode already delivered. Apply exactly what they ask and keep "
                            "everything else as it was. " + ("Only the thumbnail changes: send only the thumbnail." if revision["what"] == "thumbnail"
                                                              else "Send the new video (and a new thumbnail if the change affects it)."))
        brief["steps"] = ["Download the previous version with the commands in revision (your own computer may still have it).",
                          "Apply the requested change.", "Send what changed with the send commands.",
                          "Call farm_finish_episode with the same or a better title and a line on what you changed."]
    return brief


def _job_for_worker(job: dict, worker: str, base: str) -> dict:
    """The job as a worker reads it: what to make, the photos to fetch, and how to send the clip. Two plain commands."""
    if job.get("kind") == "episode":
        return _episode_for_worker(job, worker, base)
    link = f"t={farm.sign_link(job['id'], worker)}&w={worker}"
    refs = []
    for number, item in enumerate(job["references"]):
        for index, name in enumerate(item["files"]):
            refs.append({"who": item["name"], "file": name,
                         "download": f'curl.exe -s -o "{name}" "{base}/farm/asset/{job["id"]}/{number}/{index}?{link}"'})
    return {
        "job_id": job["id"], "shot": f"{job['number']} of {job['of']}", "story": job["title"],
        "prompt": job["prompt"], "speaker": job["speaker"], "line": job["line"],
        "seconds": job["seconds"], "aspect": job["aspect"], "reference_photos": refs,
        "send_the_clip": f'curl.exe -s -X POST -H "Content-Type: video/mp4" --data-binary "@clip.mp4" '
                         f'"{base}/farm/upload/{job["id"]}?{link}"',
        "note": "The links work only for this job and only for you, for two hours. The upload answers with ok or with "
                "the reason the clip was refused; if refused, fix it and send again.",
        "steps": [
            "Download the reference photos with the commands above.",
            "In your own browser, in the video tool of your subscription, use the photos as references and paste the prompt as it is.",
            f"The clip must last about {job['seconds']} seconds"
            + (", with the speaker saying the line in the language of the line, lips moving with the words." if job["line"] else "."),
            "Download the clip as clip.mp4 and send it with the command above.",
            "If anything blocks you (check, captcha, login, limit): call farm_report with needs_human and stop.",
        ],
    }


def call_tool(name: str, arguments: dict, worker: str, base: str) -> dict:
    """Run one tool for a person. Raises farm.FarmError with a reason a worker can act on."""
    if name == "farm_claim_job":
        job = farm.claim(worker)
        if job is None:
            return {"job": None, "message": farm.why_not(worker) or "Nothing is waiting. Try again in a few minutes."}
        return {"job": _job_for_worker(job, worker, base)}
    if name == "farm_heartbeat":
        farm.heartbeat(arguments.get("job_id", ""), worker)
        return {"ok": True}
    if name == "farm_report":
        job = farm.report(arguments.get("job_id", ""), worker, arguments.get("outcome", ""), arguments.get("reason", ""))
        return {"ok": True, "state": job["state"]}
    if name == "farm_finish_episode":
        job = farm.finish_episode(arguments.get("job_id", ""), worker, arguments.get("title", ""), arguments.get("summary", ""),
                                  arguments.get("credits", ""))
        return {"ok": True, "state": job["state"]}
    if name == "farm_status":
        return farm.counts()
    raise farm.FarmError(f"unknown tool {name}")


def _rpc(message: dict, worker: str, base: str) -> dict | None:
    """One JSON-RPC message of the MCP protocol. Notifications get no answer."""
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        asked = (message.get("params") or {}).get("protocolVersion")
        return {"jsonrpc": "2.0", "id": ident, "result": {
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "moneyprinter-farm", "version": "1.0"}, "instructions": INSTRUCTIONS}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": ident, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": ident, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        try:
            data = call_tool(str(params.get("name") or ""), params.get("arguments") or {}, worker, base)
            return {"jsonrpc": "2.0", "id": ident, "result": {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}], "isError": False}}
        except farm.FarmError as exc:
            return {"jsonrpc": "2.0", "id": ident, "result": {
                "content": [{"type": "text", "text": str(exc)}], "isError": True}}
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"method not found: {method}"}}


def connection_config(base: str, key: str) -> str:
    """What a person pastes into the MCP settings of their agent."""
    return json.dumps({"mcpServers": {"moneyprinter-farm": {
        "serverUrl": f"{base}/mcp", "headers": {"Authorization": f"Bearer {key}"}}}}, indent=2)


_PAGE = """<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Conectar mi computadora</title>
<style>body{font:16px system-ui,sans-serif;background:#0b0b0f;color:#eee;max-width:640px;margin:40px auto;padding:0 18px}
h1{font-size:1.5rem}button{font:inherit;font-weight:600;padding:.8rem 1.2rem;border:0;border-radius:10px;background:#c8ff2e;
color:#111;cursor:pointer}button:disabled{opacity:.5}pre{background:#16161d;padding:14px;border-radius:10px;overflow:auto;
white-space:pre-wrap;word-break:break-all}ol li{margin:.5rem 0}.err{color:#ff8a8a}small{color:#999}</style>
<h1>Hola, __NAME__</h1>
<p>Esta computadora va a ayudar a hacer clips con tu propia suscripción. Solo toma un minuto.</p>
<button id="go">Conectar mi computadora</button>
<p class="err" id="err"></p>
<div id="done" hidden>
<ol>
<li>Pulsa <b>Copiar configuración</b>.</li>
<li>Pégala en los ajustes de <b>MCP</b> de tu agente (en Antigravity: <i>mcp_config.json</i>) y reinícialo.</li>
<li>Escríbele al agente esto, y déjalo trabajar:</li>
</ol>
<button id="copy">Copiar configuración</button> <pre id="cfg"></pre>
<pre id="ask">__ASK__</pre>
<small>Esta configuración es solo tuya: no la compartas. El enlace de invitación ya no sirve para nadie más.</small>
</div>
<script>
const go=document.getElementById('go');
go.onclick=async()=>{go.disabled=true;
 try{const r=await fetch(location.pathname,{method:'POST'});const d=await r.json();
  if(!r.ok){throw new Error(d.reason||'No se pudo')}
  document.getElementById('cfg').textContent=d.config;document.getElementById('done').hidden=false;go.hidden=true;
  document.getElementById('copy').onclick=()=>navigator.clipboard.writeText(d.config);
 }catch(e){document.getElementById('err').textContent=e.message;go.disabled=false}}
</script></html>"""


def build_app() -> FastAPI:
    app = FastAPI(title="moneyprinter-farm", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/farm/health")
    async def health():
        return {"ok": True}

    @app.get("/join/{code}")
    async def join_page(code: str):
        name = farm.invite_name(code)
        if not name:
            return HTMLResponse("<meta charset=utf-8><p>Esta invitación ya no sirve. Pide una nueva.</p>", status_code=404)
        page = _PAGE.replace("__NAME__", html.escape(name)).replace("__ASK__", html.escape(ASK_THE_AGENT))
        return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.post("/join/{code}")
    async def join(code: str, request: Request):
        # Only the button redeems it: a chat app that previews the link must not use the invitation up.
        try:
            name, key = farm.redeem(code)
        except farm.FarmError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=410)
        return JSONResponse({"ok": True, "name": name, "config": connection_config(base_url(request), key)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/mcp")
    async def mcp(request: Request):
        worker = _who(request)
        if not worker:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
                                status_code=400)
        base = base_url(request)
        if isinstance(body, list):
            answers = [a for a in (_rpc(item, worker, base) for item in body if isinstance(item, dict)) if a]
            return JSONResponse(answers) if answers else Response(status_code=202)
        answer = _rpc(body, worker, base) if isinstance(body, dict) else None
        return JSONResponse(answer) if answer else Response(status_code=202)

    @app.get("/mcp")
    async def mcp_stream():
        return Response(status_code=405)  # no server-to-client stream: workers always ask

    @app.get("/farm/asset/{job_id}/{who}/{index}")
    async def asset(job_id: str, who: int, index: int, request: Request):
        if not _who_for_job(request, job_id):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            job = farm.get(job_id)
            path = job["references"][who]["paths"][index]
        except (farm.FarmError, IndexError, KeyError):
            return JSONResponse({"error": "not found"}, status_code=404)
        if not os.path.isfile(path):
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(path)

    @app.get("/farm/file/{job_id}/{index}")
    async def attached_file(job_id: str, index: int, request: Request):
        if not _who_for_job(request, job_id):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            path = farm.get(job_id)["attachments"][index]["path"]
        except (farm.FarmError, IndexError, KeyError):
            return JSONResponse({"error": "not found"}, status_code=404)
        if not os.path.isfile(path):
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(path)

    @app.get("/farm/tool/send.py")
    async def send_tool():
        return Response(SEND_PY, media_type="text/x-python")  # generic: it holds no secret

    @app.get("/farm/result/{job_id}/{which}")
    async def result(job_id: str, which: str, request: Request):
        if not _who_for_job(request, job_id):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            job = farm.get(job_id)
        except farm.FarmError:
            return JSONResponse({"error": "not found"}, status_code=404)
        path = (job.get("previous") or {}).get("clip" if which == "clip" else "thumbnail") or ""
        path = path if os.path.isfile(path) else (job.get("clip") if which == "clip" else job.get("thumbnail")) or ""
        return FileResponse(path) if path and os.path.isfile(path) else JSONResponse({"error": "not found"}, status_code=404)

    @app.get("/farm/upload/{job_id}/status")
    async def upload_status(job_id: str, request: Request):
        if not _who_for_job(request, job_id):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        kind = "thumbnail" if request.query_params.get("kind") == "thumbnail" else "video"
        return {"received": farm.received(job_id, kind)}

    @app.post("/farm/upload/{job_id}")
    async def upload(job_id: str, request: Request):
        worker = _who_for_job(request, job_id)
        if not worker:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if "total" in request.query_params:  # a part of a big file
            kind = "thumbnail" if request.query_params.get("kind") == "thumbnail" else "video"
            try:
                data = b"".join([chunk async for chunk in request.stream()])
                return farm.receive_part(job_id, worker, kind, int(request.query_params.get("offset", 0)),
                                         int(request.query_params["total"]), data)
            except farm.OutOfOrder as exc:
                return JSONResponse({"ok": False, "received": exc.received, "reason": str(exc)}, status_code=409)
            except (farm.FarmError, ValueError) as exc:
                return JSONResponse({"ok": False, "reason": str(exc)}, status_code=422)
        handle, temporary = tempfile.mkstemp(suffix=".mp4", dir=farm._root())
        size = 0
        try:
            with os.fdopen(handle, "wb") as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > farm.MAX_CLIP_BYTES:
                        return JSONResponse({"ok": False, "reason": "the clip is too big"}, status_code=413)
                    out.write(chunk)
            if farm.get(job_id).get("kind") == "episode":
                kind = "thumbnail" if request.query_params.get("kind") == "thumbnail" else "video"
                job = farm.submit_episode(job_id, worker, temporary, kind)
            else:
                job = farm.submit(job_id, worker, temporary)
            return {"ok": True, "state": job["state"], "warnings": job.get("flags") or []}
        except farm.FarmError as exc:
            return JSONResponse({"ok": False, "reason": str(exc)}, status_code=422)
        except Exception as exc:  # the worker is told, and the job stays with it
            logger.warning(f"farm upload failed: {exc}")
            return JSONResponse({"ok": False, "reason": f"the clip could not be read: {exc}"}, status_code=422)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)

    return app


class _Quiet(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # runs in a thread: signals belong to the main one
        return


def status() -> dict:
    with _guard:
        running = bool(_state["thread"] and _state["thread"].is_alive())
        return {"running": running, "port": _state["port"] if running else 0, "error": _state["error"],
                "address": local_address(), "public": farm.public_url()}


def start(port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> dict:
    """Open the farm's door. By default only this computer can reach it directly; the tunnel (or a
    deliberate ``host="0.0.0.0"`` for the same network) is what lets other people in."""
    with _guard:
        if _state["thread"] and _state["thread"].is_alive():
            return {"running": True, "port": _state["port"]}
        farm.signing_key()
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((host, port))
        except OSError:
            _state["error"] = f"port {port} is in use"
            return {"running": False, "port": 0, "error": _state["error"]}
        finally:
            probe.close()
        server = _Quiet(uvicorn.Config(build_app(), host=host, port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, name="farm-server", daemon=True)
        thread.start()
        _state.update(server=server, thread=thread, port=port, error="")
    for _ in range(50):  # wait until it answers
        if server.started:
            break
        time.sleep(0.1)
    logger.info(f"farm server listening on {host}:{port}")
    return {"running": True, "port": port}


def stop() -> None:
    with _guard:
        server, thread = _state["server"], _state["thread"]
        if server:
            server.should_exit = True
        _state.update(server=None, thread=None, port=0)
    if thread:
        thread.join(timeout=5)
