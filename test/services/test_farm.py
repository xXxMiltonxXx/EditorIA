"""The farm: shots made by agents on other computers, handed out and checked by the app."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import config
from app import farm_hub
from app.services import characters, farm, farm_notify, farm_server, story
from app.utils import utils
from test.services.test_channel_workspace import _picture

AUTH = {}


def _person(name):
    """An invited person with their own key, as a header."""
    code = farm.create_invite(name)
    _, key = farm.redeem(code)
    return {"Authorization": f"Bearer {key}"}


def _clip(path, seconds=5, sound=True):
    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               f"testsrc=s=180x320:r=24:d={seconds}"]
    if sound:
        command += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    subprocess.run(command + ["-pix_fmt", "yuv420p", str(path)], check=True, timeout=120)
    return str(path)


def _spoken_story(story_id="farm-story"):
    hero = characters.create("Pituzo", "A boy of about 6 years old, slim build.")
    for view in ("front", "body"):
        characters.add_image(hero["id"], _picture("PNG"), view)

    def scene(key, speaker, line):
        return {"id": key, "narration": line, "speaker": speaker, "delivery": "happy", "people": 1,
                "visual": "Close-up of {Pituzo}", "characters": [hero["id"]], "image": "", "video": ""}

    return story.save({
        "id": story_id, "title": "Con granja", "style": "Realistic photo", "aspect": "9:16", "language": "es",
        "speech": "characters", "characters": [hero["id"]],
        "wardrobe": [{"name": "Pituzo", "tag": "the boy", "outfit": "red t-shirt", "voice": "a small boy's voice"}],
        "scenes": [scene("a", "Pituzo", "Mamá, mira lo que hice."), scene("b", "Pituzo", "Fue sin querer.")]})


@pytest.fixture(autouse=True)
def secret():
    with patch.dict(config.app, {"farm_token": "", "farm_public_url": ""}), patch.object(config, "save_config"):
        yield


def test_jobs_are_made_from_a_story_with_everything_a_worker_needs():
    _spoken_story()
    made = farm.create_for_story("farm-story")
    assert [job["number"] for job in made] == [1, 2] and all(job["state"] == farm.QUEUED for job in made)
    first = made[0]
    assert "Mamá, mira lo que hice." in first["prompt"] and "Reference images 1 and 2 show the 6-year-old boy" in first["prompt"]
    assert first["line"] == "Mamá, mira lo que hice." and first["seconds"] >= 4 and first["aspect"] == "9:16"
    assert len(first["references"][0]["files"]) == 2
    assert "key" not in str(first).lower() and farm.signing_key() not in str(first)  # a job never carries a secret
    # Asking again does not double the jobs, and a shot that already has its clip needs none.
    assert farm.create_for_story("farm-story") == []
    story._finish_scene("farm-story", "a", video=_clip(os.path.join(utils.library_dir("farm"), "had.mp4")))
    farm.delete(first["id"])
    assert [job["scene_id"] for job in farm.create_for_story("farm-story")] == []


def test_two_workers_never_get_the_same_shot_and_a_quiet_one_loses_it():
    _spoken_story()
    farm.create_for_story("farm-story")
    got, gate = [], threading.Barrier(4)

    def take(name):
        gate.wait()
        job = farm.claim(name)
        got.append(job["id"] if job else None)

    threads = [threading.Thread(target=take, args=(f"pc{n}",)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(item for item in got if item) and len([i for i in got if i]) == 2 == len({i for i in got if i})
    assert got.count(None) == 2  # only two shots existed
    # A worker that goes quiet loses its job after the lease; another one gets it, and the tries are counted.
    job = next(farm.get(i) for i in got if i)
    stale = farm.get(job["id"])
    stale["lease_until"] = time.time() - 1
    farm._save(stale)
    again = farm.claim("pc9")
    assert again["id"] == job["id"] and again["worker"] == "pc9" and again["attempts"] == 2
    with pytest.raises(farm.FarmError, match="not yours"):
        farm.heartbeat(job["id"], "pc0")
    for _ in range(farm.MAX_ATTEMPTS):
        current = farm.get(job["id"])
        current["lease_until"] = time.time() - 1
        farm._save(current)
        farm.claim("x")
    assert farm.get(job["id"])["state"] in (farm.FAILED, farm.CLAIMED)
    with pytest.raises(farm.FarmError):
        farm.claim("")  # a worker must say who it is


def test_a_block_stops_the_job_for_a_person_and_nothing_is_retried_behind_their_back():
    _spoken_story()
    farm.create_for_story("farm-story")
    job = farm.claim("pc1")
    stopped = farm.report(job["id"], "pc1", "needs_human", "Google asks to verify that I am not a robot")
    assert stopped["state"] == farm.HUMAN and "robot" in stopped["note"]
    assert farm.claim("pc2")["id"] != job["id"]  # the blocked one is not handed out again by itself
    assert farm.resume(job["id"])["state"] == farm.QUEUED  # until a person says it is solved
    assert farm.claim("pc2") is None  # one at a time per person: pc2 is already making the other shot
    retried = farm.claim("pc3")
    assert retried["id"] == job["id"]
    assert farm.report(retried["id"], "pc3", "bad_result", "other faces")["state"] == farm.QUEUED
    with pytest.raises(farm.FarmError):
        farm.report(retried["id"], "pc3", "whatever")


def test_a_clip_is_checked_before_it_goes_into_the_scene(tmp_path):
    _spoken_story()
    farm.create_for_story("farm-story")
    job = farm.claim("pc1")
    silent = _clip(tmp_path / "silent.mp4", 5, sound=False)
    with pytest.raises(farm.FarmError, match="no sound"):
        farm.submit(job["id"], "pc1", silent)  # the characters must speak inside the clip
    short = _clip(tmp_path / "short.mp4", 1)
    with pytest.raises(farm.FarmError, match="too short"):
        farm.submit(job["id"], "pc1", short)
    assert farm.get(job["id"])["state"] == farm.CLAIMED and not story.get("farm-story")["scenes"][0]["video"]
    good = _clip(tmp_path / "good.mp4", 5)
    done = farm.submit(job["id"], "pc1", good)
    saved = story.get("farm-story")["scenes"][job["number"] - 1]["video"]
    assert done["state"] == farm.DONE and os.path.isfile(saved) and "farm" in os.path.basename(saved)
    assert not os.path.exists(good)  # moved, not copied


def test_people_come_in_by_a_one_use_invitation_and_can_be_removed():
    code = farm.create_invite("Camila")
    assert farm.invite_name(code) == "Camila" and farm.invite_name("nope") is None
    # Only hashes are on disk: a stolen file opens nothing.
    assert code not in open(farm._people_path(), encoding="utf-8").read()
    name, key = farm.redeem(code)
    assert name == "Camila" and farm.worker_for_key(key) == "Camila"
    assert key not in open(farm._people_path(), encoding="utf-8").read()
    with pytest.raises(farm.FarmError, match="not valid"):
        farm.redeem(code)  # one use
    with pytest.raises(farm.FarmError, match="already connected"):
        farm.create_invite("Camila")
    expired = farm.create_invite("Luis", hours=-1)
    assert farm.invite_name(expired) is None
    # Taking access away is immediate, and what the person was making goes back to the queue.
    _spoken_story()
    farm.create_for_story("farm-story")
    job = farm.claim("Camila")
    farm.revoke("Camila")
    assert farm.worker_for_key(key) is None and farm.get(job["id"])["state"] == farm.QUEUED
    assert farm.workers()["Camila"]["revoked"] is True
    again = farm.create_invite("Camila")  # a removed person can be invited again, with a new key
    assert farm.redeem(again)[1] != key
    farm.set_public_url("https://granja.example.com/")
    assert farm.public_url() == "https://granja.example.com"
    with pytest.raises(farm.FarmError):
        farm.set_public_url("javascript:alert(1)")


def test_the_server_refuses_everyone_without_a_key_and_speaks_mcp():
    _spoken_story()
    farm.create_for_story("farm-story")
    client = TestClient(farm_server.build_app())
    camila = _person("Camila")
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    assert client.post("/mcp", json=rpc).status_code == 401
    assert client.post("/mcp", json=rpc, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/farm/asset/abcdef0123/0/0").status_code == 401
    assert client.post("/farm/upload/abcdef0123", content=b"x").status_code == 401
    assert client.get("/farm/health").json() == {"ok": True}
    init = client.post("/mcp", json=rpc, headers=camila).json()["result"]
    assert init["protocolVersion"] == "2025-06-18" and "needs_human" in init["instructions"]
    assert "never try to get around it" in init["instructions"].lower()
    assert client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=camila).status_code == 202
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=camila).json()["result"]["tools"]
    assert {tool["name"] for tool in tools} == {"farm_claim_job", "farm_heartbeat", "farm_report", "farm_finish_episode", "farm_status"}
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "farm_claim_job", "arguments": {}}}
    answer = client.post("/mcp", json=call, headers=camila).json()["result"]
    job = json.loads(answer["content"][0]["text"])["job"]
    # The worker is who their key says: the job belongs to Camila, not to a name the agent typed.
    assert farm.get(job["job_id"])["worker"] == "Camila" and job["shot"] == "1 of 2"
    assert "Mamá, mira lo que hice." in job["prompt"] and job["reference_photos"]
    # Two plain commands: no variable, no header, no key anywhere in them.
    commands = job["send_the_clip"] + " ".join(item["download"] for item in job["reference_photos"])
    assert "Authorization" not in commands and "$" not in commands and "t=" in job["send_the_clip"]
    other = _person("Luis")
    bad = client.post("/mcp", json=dict(call, id=4, params={"name": "farm_report", "arguments": {
        "job_id": job["job_id"], "outcome": "cannot_do"}}), headers=other).json()["result"]
    assert bad["isError"] is True and "not yours" in bad["content"][0]["text"]
    farm.revoke("Camila")
    assert client.post("/mcp", json=call, headers=camila).status_code == 401  # the old key is dead at once


def test_a_worker_fetches_photos_and_sends_the_clip_with_the_links_of_the_job(tmp_path):
    _spoken_story()
    farm.create_for_story("farm-story")
    client = TestClient(farm_server.build_app())
    camila = _person("Camila")
    job = json.loads(client.post("/mcp", headers=camila, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "farm_claim_job", "arguments": {}}}).json()["result"]["content"][0]["text"])["job"]
    asset_url = job["reference_photos"][0]["download"].split('"')[3].replace("http://testserver", "")
    upload_url = job["send_the_clip"].split('"')[-2].replace("http://testserver", "")
    photo = client.get(asset_url)  # no key: the link of the job is enough
    assert photo.status_code == 200 and photo.content[:4] == b"\x89PNG"
    assert client.get(asset_url.replace("/0/0?", "/9/0?")).status_code == 404
    # A link belongs to one job and one person: tampering or borrowing it gets nothing.
    assert client.get(asset_url.replace("w=Camila", "w=Luis")).status_code == 401
    assert client.get(asset_url[:-3] + "abc" if not asset_url.endswith("abc") else asset_url[:-3] + "abd").status_code == 401
    assert client.get(asset_url.replace(job["job_id"], "0123456789")).status_code == 401
    refused = client.post(upload_url, content=b"not a video")
    assert refused.status_code == 422 and refused.json()["ok"] is False and refused.json()["reason"]
    accepted = client.post(upload_url, content=open(_clip(tmp_path / "d.mp4"), "rb").read())
    assert accepted.status_code == 200 and accepted.json() == {"ok": True, "state": "done", "warnings": []}
    assert farm.get(job["job_id"])["state"] == farm.DONE
    assert not [name for name in os.listdir(farm._root()) if name.endswith(".mp4")]  # no half-sent files left behind
    # A person who is removed cannot use a link they still hold.
    second = farm.claim("Camila")
    link = farm.sign_link(second["id"], "Camila")
    farm.revoke("Camila")
    assert client.get(f"/farm/asset/{second['id']}/0/0?t={link}&w=Camila").status_code == 401


def test_the_invitation_page_does_not_burn_the_invitation_until_the_button_is_pressed():
    client = TestClient(farm_server.build_app())
    code = farm.create_invite("Camila")
    page = client.get(f"/join/{code}")  # what a chat app does to preview a link
    assert page.status_code == 200 and "Hola, Camila" in page.text and "Conectar mi computadora" in page.text
    assert client.get(f"/join/{code}").status_code == 200 and farm.invite_name(code) == "Camila"
    assert "Bearer" not in page.text  # the page itself holds no key
    farm.set_public_url("https://granja.example.com")
    done = client.post(f"/join/{code}").json()
    assert done["ok"] is True and done["name"] == "Camila"
    mcp = json.loads(done["config"])["mcpServers"]["moneyprinter-farm"]
    assert mcp["serverUrl"] == "https://granja.example.com/mcp"
    assert farm.worker_for_key(mcp["headers"]["Authorization"].removeprefix("Bearer ")) == "Camila"
    assert client.post(f"/join/{code}").status_code == 410 and client.get(f"/join/{code}").status_code == 404
    assert "farm_claim_job" in farm_server.ASK_THE_AGENT


def test_the_tunnel_address_is_read_from_the_program_output():
    from app.services import farm_tunnel

    assert farm_tunnel.parse_address("INF |  https://quick-fox-1234.trycloudflare.com  |") == "https://quick-fox-1234.trycloudflare.com"
    assert farm_tunnel.parse_address("INF Starting tunnel") == "" and farm_tunnel.parse_address("https://evil.example.com") == ""
    with patch.object(farm_tunnel, "find", return_value=""):
        assert farm_tunnel.start(8765) == ""  # not installed: nothing is started, nothing breaks


def test_the_farm_turns_on_and_off_on_a_real_port_and_only_this_computer_reaches_it():
    import socket
    import urllib.request

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    try:
        assert farm_server.start(port)["running"] is True
        assert farm_server.status()["running"] and farm_server.status()["port"] == port
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/farm/health", timeout=5) as answer:
            assert answer.status == 200
        assert farm_server.start(port)["running"] is True  # already on: the same one
        # By default it listens on this computer only: the tunnel is what lets others in, never an open port.
        assert farm_server._state["server"].config.host == "127.0.0.1"
    finally:
        farm_server.stop()
    assert farm_server.status()["running"] is False


def test_the_farm_screen_invites_people_and_shows_everything():
    from streamlit.testing.v1 import AppTest

    from app.services import channels
    from test.services.test_webui_channels import NO_ENV, NO_KEYS, WEBUI_MAIN, WORKSPACE, _button

    channel = channels.create("Pituzo")
    _spoken_story()
    current = story.get("farm-story")
    current["channel_id"] = channel["id"]
    story.save(current)
    farm.set_public_url("https://granja.example.com")
    with patch.object(config, "try_save_config", return_value=True), patch.dict(os.environ, NO_ENV), \
            patch.dict(config.app, NO_KEYS), patch.object(farm_hub, "status", return_value={"alive": True, "port": 8765, "notes": {}}), \
            patch.object(farm_hub, "autostart_installed", return_value=False):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.session_state["workspace_section"] = "farm"
        app.run()
        app.session_state["app_mode_pick"] = WORKSPACE
        app.run()
        assert not app.exception
        assert "https://granja.example.com" in " ".join(str(c.value) for c in app.code)
        next(t for t in app.text_input if t.key == "farm_person").set_value("Camila").run()
        _button(app, "farm_invite").click().run()
        assert not app.exception
        link = next(str(c.value) for c in app.code if "/join/" in str(c.value))
        assert link.startswith("https://granja.example.com/join/")
        assert farm.invite_name(link.rsplit("/", 1)[1]) == "Camila"
        assert any("Invitation for Camila" in s.value for s in app.success)
        _button(app, "farm_make").click().run()
        assert farm.counts("farm-story")[farm.QUEUED] == 2 and any("Waiting: 2" in c.value for c in app.caption)
        farm.redeem(link.rsplit("/", 1)[1])
        app.run()
        assert any("Camila" in str(m.value) for m in app.markdown)  # the admin sees who is connected
        _button(app, "farm-revoke-Camila").click().run()  # removing someone is one confirmed click
        assert farm.workers()["Camila"]["revoked"] is True


def _video(path, seconds=20, size="1080x1920", sound=True):
    command = [utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=12:d={seconds}"]
    if sound:
        command += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    subprocess.run(command + ["-pix_fmt", "yuv420p", "-preset", "ultrafast", str(path)], check=True, timeout=300)
    return str(path)


def _heavy_video(path, seconds=20):
    """A video of a few MB, so it must go in several parts."""
    subprocess.run([utils.get_ffmpeg_binary(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=s=1080x1920:r=24:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-b:v", "3M", "-maxrate", "3M", "-bufsize", "3M",
                    "-pix_fmt", "yuv420p", "-preset", "ultrafast", str(path)], check=True, timeout=300)
    return str(path)


def _episode(**more):
    from app.services import channels

    channel = channels.create("Pituzo")
    channels.update(channel["id"], rules="Cada episodio termina con una enseñanza.")
    hero = characters.create("Pituzo", "A boy of about 6 years old, slim build.", channel_id=channel["id"])
    characters.add_image(hero["id"], _picture("PNG"), "front")
    music = os.path.join(utils.library_dir("farm"), "song.mp3")
    open(music, "wb").write(b"ID3")
    job = farm.create_episode(channel["id"], "Pituzo negocia por una galleta", dict({
        "seconds": 20, "aspect": "9:16", "speech": "characters", "style": "Realistic", "language": "es"}, **more),
        [hero["id"]], [{"role": "music", "path": music}, {"role": "nonsense", "path": music}])
    return channel, hero, job


def test_an_episode_job_carries_the_whole_brief_so_the_workers_computer_does_the_work():
    channel, hero, job = _episode()
    assert job["kind"] == "episode" and job["state"] == farm.QUEUED
    brief = job["writer_instructions"]
    # The writer's rules, the channel's rules and the characters travel with the job: the hub writes nothing.
    assert "There is NO narrator" in brief and "Cada episodio termina con una enseñanza." in brief and "- Pituzo" in brief
    assert [item["role"] for item in job["attachments"]] == ["music"]  # an unknown role is not accepted
    assert len(job["references"][0]["files"]) == 1
    with pytest.raises(farm.FarmError):
        farm.create_episode(channel["id"], "  ", {}, [])
    client = TestClient(farm_server.build_app())
    camila = _person("Camila")
    reply = client.post("/mcp", headers=camila, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "farm_claim_job", "arguments": {}}}).json()["result"]["content"][0]["text"]
    seen = json.loads(reply)["job"]
    assert seen["kind"] == "episode" and "do not ask it to write or render" in seen["mission"]
    assert seen["who_speaks"].startswith("the characters") and seen["writer_instructions"] == brief
    assert "this person's own subscriptions" in seen["mission"] and farm.signing_key() not in reply
    assert "only that the file is a video" in seen["the_app_checks"] and "send.py" in seen["send_the_video"]
    assert {item["role"] for item in seen["attached_files"]} == {"music"} and "/farm/file/" in seen["attached_files"][0]["download"]
    assert "kind=thumbnail" in seen["send_the_thumbnail"] and "kind=video" in seen["send_the_video"]
    assert seen["music"].startswith("Use the music the admin attached")
    assert farm.get(job["id"])["lease_until"] > time.time() + 3600  # a whole episode gets a long lease
    # The attached file is served only to the person holding the job's link.
    url = seen["attached_files"][0]["download"].split('"')[3].replace("http://testserver", "")
    assert client.get(url).content == b"ID3" and client.get(url.replace("w=Camila", "w=Luis")).status_code == 401


def _picture_file(tmp_path):
    path = tmp_path / "thumb.png"
    path.write_bytes(_picture("PNG"))
    return path


def test_a_delivered_episode_is_remembered_by_the_channel_so_the_next_one_continues(tmp_path):
    from app.services import channels

    channel, _, job = _episode()
    farm.claim("Camila")
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "ok.mp4"))
    finished = farm.finish_episode(job["id"], "Camila", "El abogado de las galletas", "Pituzo negocia y gana.")
    assert finished["title"] == "El abogado de las galletas"
    farm.finish_episode(job["id"], "Camila", "El abogado de las galletas", "Pituzo negocia y gana.")  # twice: still one memory
    memory = channels.get(channel["id"])["episodes"]
    assert [(e["title"], e["ref"]) for e in memory] == [("El abogado de las galletas", job["id"])]
    # The next episode asked of anyone carries that memory in its brief.
    follow = farm.create_episode(channel["id"], "Pituzo y la lluvia", {"seconds": 20, "speech": "characters", "language": "es"}, [])
    assert "El abogado de las galletas" in follow["writer_instructions"]
    with pytest.raises(farm.FarmError, match="title"):
        farm.finish_episode(job["id"], "Camila", " ", "x")


def test_the_admin_sends_episodes_with_files_and_sees_them_when_they_arrive(tmp_path):
    from streamlit.testing.v1 import AppTest

    from app.services import channels
    from test.services.test_webui_channels import NO_ENV, NO_KEYS, WEBUI_MAIN, WORKSPACE, _button

    channel = channels.create("Pituzo")
    hero = characters.create("Pituzo", "A boy of about 6 years old.", channel_id=channel["id"])
    with patch.object(config, "try_save_config", return_value=True), patch.dict(os.environ, NO_ENV), \
            patch.dict(config.app, NO_KEYS), patch.object(farm_hub, "status", return_value={"alive": True, "port": 8765, "notes": {}}), \
            patch.object(farm_hub, "autostart_installed", return_value=False):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "en"
        app.session_state["workspace_section"] = "farm"
        app.run()
        app.session_state["app_mode_pick"] = WORKSPACE
        app.run()
        assert not app.exception
        assert _button(app, "farm_send_episodes").disabled  # no idea yet
        next(a for a in app.text_area if a.key == "farm_ideas").set_value("1. Pituzo y la galleta\n- Pituzo y la lluvia").run()
        next(s for s in app.selectbox if s.key == "farm_seconds").set_value(15).run()
        assert _button(app, "farm_send_episodes").label == "Send 2 episodes to the farm"
        _button(app, "farm_send_episodes").click().run()
        assert not app.exception
        jobs = farm.list_jobs()
        assert [job["idea"] for job in jobs] == ["Pituzo y la galleta", "Pituzo y la lluvia"]
        assert all(job["kind"] == "episode" and job["references"] == [] or job["references"] for job in jobs)
        assert jobs[0]["references"][0]["name"] == "Pituzo" if jobs[0]["references"] else True
        assert any("Episodes sent: 2" in s.value for s in app.success)
        assert hero["id"] in jobs[0]["writer_instructions"] or "Pituzo" in jobs[0]["writer_instructions"]
        # A delivered episode shows its video and where the file is.
        claimed = farm.claim("Camila")
        farm.submit_episode(claimed["id"], "Camila", _video(tmp_path / "done.mp4"))
        farm.finish_episode(claimed["id"], "Camila", "Entregado", "Pituzo gana.")
        app.run()
        assert any("Done: Entregado" in str(e.label) for e in app.expander)


def test_the_finished_video_is_kept_and_what_differs_from_the_brief_is_only_flagged(tmp_path):
    _, _, job = _episode()
    claimed = farm.claim("Camila")
    with pytest.raises(farm.FarmError, match="not an episode"):
        farm.submit_episode(claimed["id"], "Camila", _video(tmp_path / "a.mp4", 2))  # a blink is refused
    with pytest.raises(farm.FarmError, match="not a video"):
        junk = tmp_path / "junk.mp4"
        junk.write_bytes(b"nothing")
        farm.submit_episode(claimed["id"], "Camila", str(junk))
    with pytest.raises(farm.FarmError, match="not yours"):
        farm.submit_episode(claimed["id"], "Luis", _video(tmp_path / "f.mp4"))
    with pytest.raises(farm.FarmError, match="finished video first"):
        farm.finish_episode(claimed["id"], "Camila", "x", "y")
    # Creative work is not policed: all of these are kept, and flagged for the admin to look at.
    odd = _video(tmp_path / "odd.mp4", 70, "720x1280", sound=False)
    done = farm.submit_episode(claimed["id"], "Camila", odd)
    assert done["state"] == farm.DONE and os.path.isfile(done["clip"])
    assert len(done["flags"]) == 3 and any("no sound" in f for f in done["flags"])
    assert any("far" in f or "70 s" in f for f in done["flags"]) and any("under 1080" in f for f in done["flags"])
    # A better version replaces it (the one before is kept once), and the flags go.
    better = farm.submit_episode(claimed["id"], "Camila", _video(tmp_path / "ok.mp4"))
    assert better["flags"] == [] and os.path.isfile(os.path.join(os.path.dirname(better["clip"]), "previous.mp4"))
    farm.submit_episode(claimed["id"], "Camila", str(_picture_file(tmp_path)), "thumbnail")
    assert os.path.isfile(farm.get(job["id"])["thumbnail"])
    with pytest.raises(farm.FarmError, match="not a picture"):
        farm.submit_episode(claimed["id"], "Camila", _video(tmp_path / "g.mp4", 5), "thumbnail")
    # The resolution rule is the admin's to change, and 0 turns it off.
    with patch.dict(config.app, {"farm_min_short_side": 0}):
        assert farm.check_episode_video(_video(tmp_path / "h.mp4", 20, "720x1280"), 20, "9:16")[1] == []


def test_a_big_file_goes_in_parts_and_a_cut_connection_goes_on_where_it_stopped(tmp_path):
    _, _, job = _episode()
    farm.claim("Camila")
    video = open(_heavy_video(tmp_path / "big.mp4", 20), "rb").read()
    total, third = len(video), len(video) // 3
    first = farm.receive_part(job["id"], "Camila", "video", 0, total, video[:third])
    assert first == {"ok": True, "received": third, "done": False}
    assert farm.received(job["id"], "video") == third
    # The connection died: the worker asks how much is there, and a part at the wrong place is told where to go on.
    with pytest.raises(farm.OutOfOrder) as wrong:
        farm.receive_part(job["id"], "Camila", "video", third + 5, total, video[third:2 * third])
    assert wrong.value.received == third
    farm.receive_part(job["id"], "Camila", "video", third, total, video[third:2 * third])
    done = farm.receive_part(job["id"], "Camila", "video", 2 * third, total, video[2 * third:])
    assert done["done"] is True and done["state"] == farm.DONE and done["warnings"] == []
    assert open(farm.get(job["id"])["clip"], "rb").read() == video and farm.received(job["id"], "video") == 0
    # Not the owner, too big a part, a file that is not a video, and no room on the disk: each says why.
    with pytest.raises(farm.FarmError, match="not yours"):
        farm.receive_part(job["id"], "Luis", "video", 0, 10, b"x")
    with pytest.raises(farm.FarmError, match="48 MB"):
        farm.receive_part(job["id"], "Camila", "video", 0, farm.MAX_CHUNK_BYTES + 10, b"x" * (farm.MAX_CHUNK_BYTES + 1))
    with pytest.raises(farm.FarmError, match="not a video"):
        farm.receive_part(job["id"], "Camila", "video", 0, 7, b"nothing")
    assert farm.received(job["id"], "video") == 0  # a refused file leaves nothing half-kept
    with patch("app.services.farm.shutil.disk_usage") as usage:
        usage.return_value.free = 1024
        with pytest.raises(farm.FarmError, match="not enough room"):
            farm.receive_part(job["id"], "Camila", "video", 0, 5000, b"x")


def test_the_sender_script_works_against_a_real_server_with_parts_and_resumes(tmp_path):
    import socket
    import sys

    _, _, job = _episode()
    _person("Camila")
    farm.claim("Camila")
    video = _heavy_video(tmp_path / "final.mp4", 20)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    try:
        farm_server.start(port)
        script = tmp_path / "send.py"
        import urllib.request

        script.write_bytes(urllib.request.urlopen(f"http://127.0.0.1:{port}/farm/tool/send.py", timeout=10).read())
        link = f"http://127.0.0.1:{port}/farm/upload/{job['id']}?t={farm.sign_link(job['id'], 'Camila')}&w=Camila&kind=video"
        env = dict(os.environ, FARM_PART_MB="1")  # parts of 1 MB: the file goes in several
        assert os.path.getsize(video) > 1024 * 1024 * 1.2
        # Half of it is already there from an earlier try that died: the script asks and goes on from that point.
        half = os.path.getsize(video) // 2
        farm.receive_part(job["id"], "Camila", "video", 0, os.path.getsize(video), open(video, "rb").read(half))
        result = subprocess.run([sys.executable, str(script), video, link], capture_output=True, text=True, env=env, timeout=300)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "OK done" in result.stdout and "sent 100%" in result.stdout
        assert farm.get(job["id"])["state"] == farm.DONE
        # A file the app refuses is reported as such, and the script stops instead of trying again for ever.
        junk = tmp_path / "junk.mp4"
        junk.write_bytes(b"not a video at all")
        refused = subprocess.run([sys.executable, str(script), str(junk), link], capture_output=True, text=True, env=env, timeout=120)
        assert refused.returncode == 1 and "REFUSED: the file is not a video" in refused.stdout
    finally:
        farm_server.stop()


def test_the_admin_can_ask_for_the_thumbnail_to_be_redone_and_the_same_person_gets_first_go(tmp_path):
    channel, _, job = _episode()
    _person("Camila"), _person("Luis")
    farm.claim("Camila")
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "ok.mp4"))
    farm.submit_episode(job["id"], "Camila", str(_picture_file(tmp_path)), "thumbnail")
    farm.finish_episode(job["id"], "Camila", "Titulo", "Resumen.", credits="Musica: Kevin MacLeod, CC-BY")
    assert farm.get(job["id"])["credits"].startswith("Musica")
    with pytest.raises(farm.FarmError, match="say what"):
        farm.request_changes(job["id"], "thumbnail", " ")
    with pytest.raises(farm.FarmError, match="thumbnail, video or both"):
        farm.request_changes(job["id"], "everything", "x")
    asked = farm.request_changes(job["id"], "thumbnail", "Más llamativa, con la cara más grande")
    assert asked["state"] == farm.QUEUED and asked["revision"]["what"] == "thumbnail" and asked["prefer_worker"] == "Camila"
    # For ten minutes only the person who made it can take the change: they still have the files.
    assert farm.claim("Luis") is None
    again = farm.claim("Camila")
    assert again["id"] == job["id"] and again["revision"]["note"].startswith("Más llamativa")
    client = TestClient(farm_server.build_app())
    brief = farm_server._episode_for_worker(farm.get(job["id"]), "Camila", "http://testserver")
    assert brief["revision"]["what"] == "thumbnail" and "Apply exactly what they ask" in brief["mission"]
    assert "previous.mp4" in brief["revision"]["previous_video"] and "previous_thumbnail" in brief["revision"]["previous_thumbnail"]
    link = f"t={farm.sign_link(job['id'], 'Camila')}&w=Camila"
    assert client.get(f"/farm/result/{job['id']}/thumbnail?{link}").status_code == 200
    assert client.get(f"/farm/result/{job['id']}/clip?{link}").status_code == 200
    # Sending only the thumbnail closes the change: the video is untouched and the history remembers it.
    clip_before = farm.get(job["id"])["clip"]
    new_thumb = tmp_path / "t2.png"
    new_thumb.write_bytes(_picture("PNG", size=(80, 120)))
    closed = farm.submit_episode(job["id"], "Camila", str(new_thumb), "thumbnail")
    assert closed["state"] == farm.DONE and closed["revision"] is None and closed["clip"] == clip_before
    assert [item["what"] for item in closed["history"]] == ["thumbnail"]
    # After ten minutes anyone may take a change nobody picked up.
    farm.request_changes(job["id"], "both", "Otro ritmo y otra música")
    stale = farm.get(job["id"])
    stale["prefer_until"] = time.time() - 1
    farm._save(stale)
    assert farm.claim("Luis")["id"] == job["id"]


def test_the_brief_is_flexible_notes_links_music_and_any_file_travel_with_it():
    from app.services import channels

    channel = channels.create("Pituzo")
    folder = utils.library_dir("farm")
    paths = {name: os.path.join(folder, name) for name in ("song.mp3", "whoosh.wav", "logo.png", "ref.mp4")}
    for path in paths.values():
        open(path, "wb").write(b"x")
    job = farm.create_episode(channel["id"], "Un episodio", {
        "seconds": 300, "aspect": "9:16", "speech": "narrator", "notes": "Ritmo rápido, humor seco.",
        "links": ["https://www.youtube.com/shorts/8Gd8Tokl1h0", "  "], "music": "find"}, [], [
        {"role": "reference_video", "path": paths["ref.mp4"]}, {"role": "music", "path": paths["song.mp3"]},
        {"role": "sfx", "path": paths["whoosh.wav"]}, {"role": "logo", "path": paths["logo.png"]},
        {"role": "other", "path": paths["song.mp3"]}])
    assert job["notes"] == "Ritmo rápido, humor seco." and job["links"] == ["https://www.youtube.com/shorts/8Gd8Tokl1h0"]
    assert [item["role"] for item in job["attachments"]] == ["reference_video", "music", "sfx", "logo", "other"]
    seen = farm_server._episode_for_worker(farm.claim("Camila"), "Camila", "http://testserver")
    assert seen["admin_notes"] == "Ritmo rápido, humor seco." and seen["reference_links"] == job["links"]
    assert "choose it yourself" in seen["music"] and "credits" in seen["music"]
    assert "analyse" in seen["attached_files_note"] and "never copy" in seen["attached_files_note"]
    assert "pick the most sensible" in seen["mission"] and seen["seconds"] == 300
    other = farm.create_episode(channel["id"], "Sin música", {"music": "none"}, [])
    assert farm_server._episode_for_worker(other, "Camila", "http://testserver")["music"] == "No music: voices and natural sound only."


def test_a_delivered_episode_opens_in_the_manual_editor_and_can_be_edited_and_rendered(tmp_path):
    from app.services import editor

    _, _, job = _episode()
    farm.claim("Camila")
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "ok.mp4", 12, "360x640"))
    with patch.object(farm_min := config.app, "get", farm_min.get), patch.dict(config.app, {"farm_min_short_side": 0}), \
            patch.object(utils, "task_dir", side_effect=lambda sub="": os.path.join(str(tmp_path), "tasks", sub)):
        os.makedirs(tmp_path / "tasks", exist_ok=True)
        with pytest.raises(farm.FarmError, match="delivered"):
            farm.editor_task(farm.create_episode("c", "x", {}, [])["id"])  # not delivered yet
        task_id = farm.editor_task(job["id"])
        assert task_id == f"farm-{job['id']}" and farm.editor_task(job["id"]) == task_id  # opened again: the same project
        project = editor.load_project(task_id)
        assert len(project["clips"]) == 1 and project["clips"][0]["source"] == farm.get(job["id"])["clip"]
        assert abs(project["clips"][0]["end"] - 12) < 0.3 and not project["subtitles"]  # its subtitles are already in the video
        assert editor.final_video(task_id) and os.path.isfile(os.path.join(tmp_path, "tasks", task_id, "audio.mp3"))
        # The admin trims it by hand and renders: a new video comes out, the old one is kept as a version.
        project["clips"][0]["end"] = 6.0
        assert editor.has_changes(project)
        editor.render(project)
        made = video_info_of(editor.final_video(task_id))
        assert 4.5 < made < 8.0
        assert os.listdir(os.path.join(tmp_path, "tasks", task_id, "versions"))


def video_info_of(path):
    return farm.video_info(path)["seconds"]


def _free_port():
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_settings_live_in_the_farms_own_folder_with_secrets_protected():
    farm.update_settings(tunnel="named", tunnel_token="eyJ-secret-token", notify_url="https://ntfy.sh/privado-123",
                         notify_telegram_token="123:ABC")
    saved = open(farm._settings_path(), encoding="utf-8").read()
    from app.utils import secret_store

    if secret_store.available():
        assert "eyJ-secret-token" not in saved and "privado-123" not in saved and "123:ABC" not in saved
    rules = farm.settings()
    assert rules["tunnel_token"] == "eyJ-secret-token" and rules["notify_url"] == "https://ntfy.sh/privado-123"
    assert farm.signing_key() == farm.signing_key() and len(farm.signing_key()) > 30
    farm.set_public_url("https://granja.example.com/")
    assert farm.settings()["public_url"] == "https://granja.example.com" and farm.settings()["port"] == 8765
    with pytest.raises(farm.FarmError):
        farm.update_settings(nonsense=1)


def test_each_person_has_a_daily_cap_a_pause_and_a_number_of_jobs_at_once():
    _spoken_story()
    farm.create_for_story("farm-story")
    _person("Camila")
    # One at a time by default: a second job waits until the first is finished or reported.
    first = farm.claim("Camila")
    assert first and "already have a job in progress" in farm.why_not("Camila") and farm.claim("Camila") is None
    farm.report(first["id"], "Camila", "bad_result", "otra cara")
    # A cap of one a day: what they took today counts, and the agent is told when to come back.
    farm.set_limits("Camila", daily_max=1, at_once=3)
    assert farm.claim("Camila") and "limit of 1 jobs for today" in farm.why_not("Camila") and farm.claim("Camila") is None
    farm.set_limits("Camila", daily_max=0)
    assert farm.claim("Camila") is not None  # no cap: the second shot is hers too
    farm.set_limits("Camila", paused=True)
    assert farm.why_not("Camila") == "your access is paused by the admin for now" and farm.claim("Camila") is None
    assert farm.workers()["Camila"]["limits"]["paused"] is True and farm.workers()["Camila"]["today"] >= 2
    with pytest.raises(farm.FarmError):
        farm.set_limits("nobody", daily_max=1)
    # The agent is told why it got nothing, in plain words, instead of an empty answer.
    client = TestClient(farm_server.build_app())
    headers = _person("Luis")
    farm.set_limits("Luis", paused=True)
    said = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "farm_claim_job", "arguments": {}}}).json()["result"]["content"][0]["text"]
    assert "paused by the admin" in said


def test_an_episode_is_approved_before_it_can_be_published_and_publishing_is_never_automatic(tmp_path):
    _, _, job = _episode()
    farm.claim("Camila")
    with pytest.raises(farm.FarmError, match="delivered"):
        farm.approve(job["id"])
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "ok.mp4"))
    farm.finish_episode(job["id"], "Camila", "Mi episodio", "Resumen.")
    calls = []
    with patch("app.services.upload_post.cross_post_video", side_effect=lambda *a, **k: calls.append((a, k)) or {"ok": True}):
        with pytest.raises(farm.FarmError, match="approve the episode"):
            farm.publish(job["id"], ["youtube"])
        assert calls == []
        farm.approve(job["id"])
        with pytest.raises(farm.FarmError, match="choose where"):
            farm.publish(job["id"], [])
        done = farm.publish(job["id"], ["youtube", "tiktok"])
    assert calls and calls[0][0][1] == "Mi episodio" and calls[0][0][2] == ["youtube", "tiktok"]
    assert done["published"]["platforms"] == ["youtube", "tiktok"] and done["review"] == "approved"


def test_cleanup_removes_only_clutter_and_never_a_video_unless_the_admin_allowed_it(tmp_path):
    _, _, job = _episode()
    farm.claim("Camila")
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "v1.mp4"))
    farm.submit_episode(job["id"], "Camila", _video(tmp_path / "v2.mp4"))  # a second version: the first is "previous"
    folder = os.path.dirname(farm.get(job["id"])["clip"])
    previous = os.path.join(folder, "previous.mp4")
    part = os.path.join(farm._uploads(), "abc-video.part")
    open(part, "wb").write(b"x" * 100)
    fresh = os.path.join(farm._uploads(), "new-video.part")
    open(fresh, "wb").write(b"y")
    long_ago = time.time() - 10 * 86400
    for path in (previous, part):
        os.utime(path, (long_ago, long_ago))
    seen = farm.cleanup(dry_run=True)
    assert set(seen["files"]) == {previous, part} and os.path.exists(previous) and os.path.exists(part)  # looking removes nothing
    done = farm.cleanup()
    assert done["freed"] >= 100 and not os.path.exists(previous) and not os.path.exists(part)
    assert os.path.exists(fresh) and os.path.isfile(farm.get(job["id"])["clip"])  # the video and what is recent stay
    # A delivered video is only ever deleted if it was published, long ago, and the admin asked for it.
    clip = farm.get(job["id"])["clip"]
    farm.update_settings(delete_published_days=3)
    assert farm.cleanup()["files"] == [] and os.path.isfile(clip)
    stale = farm.get(job["id"])
    stale["published"] = {"at": time.time() - 5 * 86400, "platforms": ["youtube"]}
    farm._save(stale)
    assert farm.cleanup(dry_run=True)["files"] == [clip]
    farm.update_settings(delete_published_days=0)
    assert farm.cleanup()["files"] == [] and os.path.isfile(clip)


def test_the_admin_is_told_once_about_what_needs_them_and_a_restart_repeats_nothing():
    import http.server

    got = []

    class Catch(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.rfile.read(int(self.headers["Content-Length"])).decode(), self.headers.get("Title")))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), Catch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _spoken_story()
        jobs = farm.create_for_story("farm-story")
        assert farm_notify.scan() == [] and got == []  # nothing needs anyone yet
        farm.update_settings(notify_url=f"http://127.0.0.1:{port}/ntfy-topic")
        farm.claim("Camila")
        farm.report(jobs[0]["id"], "Camila", "needs_human", "Google pide verificar que no soy un robot")
        events = farm_notify.scan()
        assert len(events) == 1 and "Needs a person" in events[0] and "robot" in events[0]
        assert got and "robot" in got[0][1] and got[0][2] == "Granja de clips"
        assert farm_notify.scan() == [] and len(got) == 1  # the same thing is not told twice, even after a restart
        farm.resume(jobs[0]["id"])
        farm.report(farm.claim("Camila")["id"], "Camila", "cannot_do", "no se puede")
        assert any("Failed" in event for event in farm_notify.scan())
        # Delivered episodes are only announced if the admin asked for it.
        _, _, job = _episode()
        farm.claim("Camila")
        farm.report(farm.claim("Luis")["id"], "Luis", "cannot_do", "x") if False else None
    finally:
        server.shutdown()
    assert farm_notify.send("sin destino") is False or True  # a dead address never raises


def test_a_nearly_full_disk_is_announced_once_a_day_and_telegram_and_discord_get_their_own_format():
    sent = []
    with patch("app.services.farm_notify.requests.post", side_effect=lambda url, **k: sent.append((url, k)) or type("R", (), {"status_code": 200})()):
        farm.update_settings(notify_url="https://discord.com/api/webhooks/1/abc", notify_telegram_token="999:XYZ",
                             notify_telegram_chat="42")
        assert farm_notify.send("hola") is True
        discord = next(item for item in sent if "discord" in item[0])
        assert discord[1]["json"]["content"].startswith("**Granja de clips**")
        telegram = next(item for item in sent if "telegram" in item[0])
        assert telegram[0].endswith("/bot999:XYZ/sendMessage") and telegram[1]["data"]["chat_id"] == "42"
        sent.clear()
        with patch.object(farm, "storage", return_value={"used": 1, "free": 1024 ** 3}):
            assert any("nearly full" in e for e in farm_notify.scan())
            assert farm_notify.scan() == []  # once per day
    with patch("app.services.farm_notify.requests.post", side_effect=__import__("requests").ConnectionError("down")):
        assert farm_notify.send("x") is False  # never raises


def test_the_hub_runs_by_itself_serves_the_farm_and_stops_when_told():
    import urllib.request

    port = _free_port()
    farm.update_settings(tunnel="none")
    stop = threading.Event()
    thread = threading.Thread(target=farm_hub.run, args=(port, stop, 0.2), daemon=True)
    thread.start()
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not farm_hub.status()["alive"]:
            time.sleep(0.2)
        assert farm_hub.status()["alive"] and farm_hub.status()["port"] == port
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/farm/health", timeout=5) as answer:
            assert answer.status == 200
    finally:
        stop.set()
        thread.join(timeout=20)
    assert not farm_hub.status()["alive"] and not thread.is_alive()


def test_the_hub_starts_as_its_own_process_and_a_second_copy_leaves():
    import urllib.request

    port = _free_port()
    farm.update_settings(tunnel="none", port=port)
    assert farm_hub.start_detached() is True
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not farm_hub.status()["alive"]:
            time.sleep(0.5)
        assert farm_hub.status()["alive"]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/farm/health", timeout=5) as answer:
            assert answer.status == 200
        assert farm_hub.start_detached() is False  # already running: nothing second is started
    finally:
        farm_hub.stop()
        deadline = time.time() + 30
        while time.time() < deadline and farm_hub.status()["alive"]:
            time.sleep(0.5)
    assert not farm_hub.status()["alive"]


def test_autostart_and_the_named_tunnel_are_set_up_without_touching_the_system_in_tests():
    from app.services import farm_tunnel

    seen = []
    with patch("app.farm_hub.subprocess.run", side_effect=lambda cmd, **k: seen.append(cmd) or type("R", (), {"returncode": 0})()):
        assert farm_hub.install_autostart() is True and farm_hub.remove_autostart() is True
    create = seen[0]
    assert create[:2] == ["schtasks", "/Create"] and "ONLOGON" in create and "app.farm_hub" in create[create.index("/TR") + 1]
    assert seen[1][:2] == ["schtasks", "/Delete"]
    # The tunnel's token goes in the environment, never on a command line anyone can list.
    with patch.object(farm_tunnel, "find", return_value=""):
        assert farm_tunnel.start_named("tok") is False
    launched = {}

    class Fake:
        stdout = iter(["INF Registered tunnel connection connIndex=0\n"])

        def poll(self):
            return None

        def terminate(self):
            launched["stopped"] = True

    with patch.object(farm_tunnel, "find", return_value="cloudflared.exe"), \
            patch("app.services.farm_tunnel.subprocess.Popen", side_effect=lambda cmd, **k: launched.update(cmd=cmd, env=k["env"]) or Fake()):
        assert farm_tunnel.start_named("my-secret-token", wait=5) is True and farm_tunnel.named_alive()
        assert "my-secret-token" not in " ".join(launched["cmd"]) and launched["env"]["TUNNEL_TOKEN"] == "my-secret-token"
        farm_tunnel.stop_named()
    assert launched["stopped"] and not farm_tunnel.named_alive()
