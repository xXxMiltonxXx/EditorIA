"""Channels (bible, documents, memory) and the writing-model routing."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.services import channels, llm, story


@pytest.fixture(autouse=True)
def channel_root(tmp_path):
    with patch.object(channels, "_root", return_value=str(tmp_path)):
        yield tmp_path


def _pdf_with_text(text: str) -> bytes:
    """A one-page PDF with real text, built by hand (no PDF writer needed)."""
    stream = f"BT /F1 12 Tf 20 700 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def test_bible_documents_and_memory_reach_the_writer():
    channel = channels.create("Las aventuras de Pituzo")
    channels.update(channel["id"], tone="Tierno y gracioso", rules="Pituzo nunca habla")
    lore = (
        "Pituzo es un perro salchicha marron que vive en Lima.\n\n"
        "La abuela Rosa cocina picarones los domingos y Pituzo siempre intenta robarlos.\n\n"
        + "\n\n".join(f"Relleno sin relacion numero {n} sobre astronomia." for n in range(40))
    )
    channels.add_document(channel["id"], "mundo.md", lore.encode("utf-8"))
    channels.add_episode(channel["id"], "El hueso perdido", "Pituzo busca su hueso y lo encuentra en el jardin.",
                         "story", "story-1", ["Pituzo"])

    block = channels.context(channel["id"], "Pituzo y los picarones de la abuela")
    assert "Tierno y gracioso" in block and "Pituzo nunca habla" in block
    assert "El hueso perdido" in block  # continuity with past episodes
    assert "picarones" in block  # the related passage of the document
    assert "numero 39" not in block  # unrelated passages stay out
    assert len(block) <= channels.CONTEXT_CHARS + 200


def test_the_same_episode_is_updated_not_doubled():
    channel = channels.create("Serie")
    channels.add_episode(channel["id"], "Uno", "Primera version.", "video", "task-1")
    channels.add_episode(channel["id"], "Uno", "Version final.", "video", "task-1")
    episodes = channels.get(channel["id"])["episodes"]
    assert [episode["summary"] for episode in episodes] == ["Version final."]


def test_pdf_text_is_read_and_bad_files_are_refused():
    text = channels.extract_text("guia.pdf", _pdf_with_text("Regla de oro del canal"))
    assert "Regla de oro del canal" in text
    with pytest.raises(channels.ChannelError):
        channels.extract_text("video.mp4", b"x")
    with pytest.raises(channels.ChannelError):
        channels.extract_text("vacio.txt", b"   ")


def test_uploading_a_document_again_replaces_it():
    channel = channels.create("Docs")
    channels.add_document(channel["id"], "a.txt", b"primera")
    channels.add_document(channel["id"], "a.txt", b"segunda version")
    documents = channels.get(channel["id"])["documents"]
    assert len(documents) == 1
    assert channels.document_text(channel["id"], documents[0]["id"]) == "segunda version"


def test_no_channel_means_no_context():
    assert channels.context("") == ""
    assert channels.context("does-not-exist") == ""


def test_scripts_use_the_writing_model_and_fall_back_to_the_main_one():
    settings = {"llm_provider": "ollama", "writer_llm_provider": "claude_code"}
    seen = []

    def model(prompt, app_config=None):
        seen.append(app_config["llm_provider"])
        if app_config["llm_provider"] == "claude_code":
            return "Error: not logged in"
        return "Un guion escrito por el modelo principal."

    with patch.object(llm, "_generate_response", side_effect=model):
        script = llm.generate_script("perros", app_config=settings)
    assert script == "Un guion escrito por el modelo principal."
    assert seen[:2] == ["claude_code", "ollama"]


def test_quick_tasks_keep_the_main_model():
    settings = {"llm_provider": "ollama", "writer_llm_provider": "claude_code"}
    with patch.object(llm, "_generate_response", return_value="perro, parque") as model:
        llm.generate_terms("perros", "guion", amount=2, app_config=settings)
    assert all(call.kwargs.get("app_config", {}).get("llm_provider") == "ollama" for call in model.call_args_list)


def test_no_writing_model_keeps_the_old_call():
    assert llm.writer_provider({"llm_provider": "ollama"}) == ""
    assert llm.writer_provider({"llm_provider": "ollama", "writer_llm_provider": "ollama"}) == ""
    assert llm.writer_provider({"llm_provider": "ollama", "writer_llm_provider": "nope"}) == ""
    with patch.object(llm, "_generate_response", return_value="ok") as model:
        llm.generate_writing("hola")
    model.assert_called_once_with(prompt="hola")


def test_channel_context_goes_into_the_script_prompt():
    prompt = llm.build_script_prompt("perros", channel_context="# Channel bible: Pituzo")
    assert "# Channel bible: Pituzo" in prompt
    assert prompt.index("# Channel bible: Pituzo") < prompt.index("# Required Output")


def test_a_story_for_a_channel_uses_its_bible_and_is_remembered():
    channel = channels.create("Pituzo")
    channels.update(channel["id"], rules="Siempre termina con una sonrisa")
    reply = (
        '{"title": "Pituzo y la lluvia", "hook_title": "Llueve", "summary": "Pituzo descubre la lluvia.",'
        ' "scenes": [{"narration": "Llueve.", "visual": "Rain", "characters": []},'
        ' {"narration": "Pituzo sonrie.", "visual": "Smile", "characters": []}]}'
    )
    prompts = []

    def model(prompt, app_config=None):
        prompts.append(prompt)
        return reply

    with patch.object(llm, "_generate_response", side_effect=model):
        written = story.write("Pituzo ve la lluvia", [], 15, "es", "", channel_id=channel["id"])
    try:
        assert "Siempre termina con una sonrisa" in prompts[0]
        episodes = channels.get(channel["id"])["episodes"]
        assert episodes[-1]["ref"] == written["id"]
        assert episodes[-1]["summary"] == "Pituzo descubre la lluvia."
    finally:
        import shutil

        shutil.rmtree(story._folder(written["id"]), ignore_errors=True)


def test_claude_cli_is_found_after_install_without_a_new_path(tmp_path):
    fake = tmp_path / "claude.exe"
    fake.write_bytes(b"")
    with patch.object(llm.shutil, "which", return_value=None), \
            patch.object(llm, "_claude_cli_fallbacks", return_value=[str(fake)]):
        assert llm.find_claude_cli("") == str(fake)
    with patch.object(llm.shutil, "which", return_value=None), \
            patch.object(llm, "_claude_cli_fallbacks", return_value=[]):
        assert llm.find_claude_cli("") == ""
