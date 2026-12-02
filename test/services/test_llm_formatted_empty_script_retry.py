from unittest.mock import patch

from app.services import llm


def test_formatting_only_output_retries_instead_of_returning_empty_script():
    with patch.object(llm, "_generate_response", side_effect=[
        "[Scene opening]\n\n(Voiceover begins)", "An ocean wave rolls onto the shore."
    ]) as provider:
        script = llm.generate_script("Ocean")
    assert script == "An ocean wave rolls onto the shore."
    assert provider.call_count == 2


def test_meaningful_script_whitespace_and_paragraphs_survive_formatting():
    with patch.object(llm, "_generate_response", return_value="  First paragraph.\n\nSecond paragraph.  ") as provider:
        assert llm.generate_script("Ocean", paragraph_number=2) == "First paragraph.\n\nSecond paragraph."
    assert provider.call_count == 1


def test_wrong_paragraph_count_retries_with_the_original_style_and_all_constraints():
    wanted = "¡Mira esto!\n \r\nHay algo oculto.\r\n\r\n¿Lo viste?\n\nAhí está el truco."
    with patch.object(llm, "_generate_response", side_effect=["Un párrafo.", wanted]) as provider:
        script = llm.generate_script(
            "Optical illusions", language="es-ES", paragraph_number=4,
            video_script_prompt="estilo TikTok para jóvenes",
            target_seconds=15, channel_context="## Tone and voice\nFormal, for adults.",
        )

    assert script == "¡Mira esto!\n\nHay algo oculto.\n\n¿Lo viste?\n\nAhí está el truco."
    initial, retry = [call.kwargs["prompt"] for call in provider.call_args_list]
    assert initial.index("Formal, for adults.") < initial.index("estilo TikTok para jóvenes")
    assert "language: es-ES" in initial
    assert "15 seconds" in initial
    assert "Return exactly 4 non-empty paragraphs" in initial
    assert retry.startswith(initial)
    assert "The previous paragraph count was 1." in retry


def test_wrong_paragraph_count_is_rejected_after_retries():
    with patch.object(llm, "_generate_response", return_value="Un párrafo.") as provider:
        assert llm.generate_script("tema", paragraph_number=4) == ""
    assert provider.call_count == llm._max_retries
