"""Tests for the hook title, highlighted subtitles and music ducking."""
import os
import unittest
from unittest.mock import patch

import numpy as np
from moviepy import AudioClip
from PIL import ImageFont

from app.models.schema import VideoParams
from app.services import llm, video
from app.utils import utils


def _font_path():
    fonts = utils.font_dir()
    for name in ("MicrosoftYaHeiBold.ttc", "STHeitiMedium.ttc", "Charm-Bold.ttf"):
        candidate = os.path.join(fonts, name)
        if os.path.exists(candidate):
            return candidate
    return None


class TestHookTitle(unittest.TestCase):
    def test_clean_hook_title_strips_labels_quotes_and_long_tails(self):
        self.assertEqual(llm._clean_hook_title('Title: "Nadie te dice esto"'), "Nadie te dice esto")
        self.assertEqual(
            llm._clean_hook_title("uno dos tres\nsegunda línea"), "uno dos tres"
        )
        self.assertEqual(llm._clean_hook_title("   "), "")

    def test_saved_older_default_prompt_still_gets_the_hook_rules(self):
        previous = llm._PREVIOUS_DEFAULT_SCRIPT_SYSTEM_PROMPTS[0]
        self.assertNotIn("hook", previous)
        self.assertTrue(llm.is_default_script_system_prompt(previous))
        self.assertFalse(llm.is_default_script_system_prompt("Write like a pirate."))
        prompt = llm.build_script_prompt("café", "", 1, "", previous)
        self.assertIn("the first sentence is the hook", prompt)

    def test_long_titles_are_asked_again_never_cut(self):
        too_long = " ".join(["palabra"] * 12)
        replies = iter([too_long, "El secreto árabe del café"])
        with patch.object(llm, "_generate_response", side_effect=lambda *a, **k: next(replies)):
            self.assertEqual(llm.generate_hook_title("café", "..."), "El secreto árabe del café")
        with patch.object(llm, "_generate_response", return_value=too_long):
            self.assertEqual(llm.generate_hook_title("café", "..."), "")

    def test_generate_hook_title_returns_empty_on_provider_error(self):
        with patch.object(llm, "_generate_response", return_value="Error: no key"):
            self.assertEqual(llm.generate_hook_title("café", "El café..."), "")
        with patch.object(llm, "_generate_response", return_value="«El secreto del café»"):
            self.assertEqual(llm.generate_hook_title("café", "El café..."), "El secreto del café")

    def test_title_avoids_the_subtitle_area(self):
        def ratio(**kwargs):
            return video._hook_title_top_ratio(VideoParams(video_subject="x", **kwargs))

        self.assertGreater(ratio(subtitle_position="top"), 0.3)
        self.assertLess(ratio(subtitle_position="two_thirds_bottom"), 0.1)
        self.assertLess(ratio(subtitle_position="bottom"), 0.2)
        self.assertGreater(ratio(subtitle_position="custom", custom_position=20), 0.5)


class TestWordTokenSpans(unittest.TestCase):
    def test_tokens_follow_tts_words_even_with_punctuation(self):
        words = [(1.0, 1.4, "Hola"), (1.5, 1.9, "mundo"), (2.0, 2.6, "1969")]
        spans = video._word_token_spans(["Hola,", "mundo", "1969."], 0.9, 3.0, words)
        self.assertEqual(spans, [(0.9, 1.5), (1.5, 2.0), (2.0, 3.0)])

    def test_one_tts_word_covering_two_tokens(self):
        words = [(0.0, 0.5, "Washington"), (0.5, 1.2, "D.C.")]
        spans = video._word_token_spans(["Washington", "D.", "C."], 0.0, 2.0, words)
        self.assertEqual([round(start, 2) for start, _ in spans], [0.0, 0.5, 0.5])
        self.assertEqual(spans[-1][1], 2.0)

    def test_falls_back_to_length_when_words_do_not_match(self):
        spans = video._word_token_spans(["aa", "aaaa", "aa"], 0.0, 8.0, [])
        self.assertEqual(spans, [(0.0, 2.0), (2.0, 6.0), (6.0, 8.0)])

    def test_words_in_cue_keep_only_words_starting_inside(self):
        words = [(0.0, 0.4, "a"), (1.0, 1.4, "b"), (2.0, 2.4, "c")]
        self.assertEqual(video._words_in_cue(words, 0.98, 2.0), [(1.0, 1.4, "b")])

    def test_scripts_without_spaces_are_not_highlighted(self):
        self.assertTrue(video._can_highlight_words("El café es una bebida"))
        self.assertFalse(video._can_highlight_words("咖啡是一种饮料"))


@unittest.skipIf(_font_path() is None, "no bundled font")
class TestHighlightRendering(unittest.TestCase):
    def test_active_word_uses_highlight_colour(self):
        font = ImageFont.truetype(_font_path(), 40)
        tokens = ["uno", "dos", "tres"]
        kwargs = dict(
            font=font, max_width=600, fill=(255, 255, 255), stroke_fill=(0, 0, 0),
            stroke_width=2, active_fill=(255, 0, 0),
        )
        plain = video._render_text_block(tokens, active_index=-1, **kwargs)
        lit = video._render_text_block(tokens, active_index=1, **kwargs)
        red = (lit[..., 0] > 200) & (lit[..., 1] < 60) & (lit[..., 3] > 200)
        self.assertTrue(red.any())
        self.assertFalse(((plain[..., 0] > 200) & (plain[..., 1] < 60) & (plain[..., 3] > 200)).any())

    def test_long_lines_wrap(self):
        font = ImageFont.truetype(_font_path(), 40)
        lines = video._wrap_tokens(["palabra"] * 12, font, 400)
        self.assertGreater(len(lines), 1)
        self.assertEqual(sum(len(line) for line in lines), 12)

    def test_one_clip_per_word_covering_the_line(self):
        params = VideoParams(video_subject="x", font_size=40)
        clips = video._highlighted_line_clips(
            "uno dos tres", 1.0, 4.0, [], _font_path(), params, 600, None
        )
        self.assertEqual(len(clips), 3)
        self.assertAlmostEqual(clips[0].start, 1.0)
        self.assertAlmostEqual(clips[-1].end, 4.0)
        self.assertEqual({clip.size for clip in clips}.__len__(), 1)


class TestMusicDucking(unittest.TestCase):
    def _speech_with_gap(self, fps=8000):
        t = np.arange(int(fps * 5)) / fps
        tone = 0.5 * np.sin(2 * np.pi * 220 * t)
        tone[(t >= 2.0) & (t < 3.0)] = 0.0
        return np.stack([tone, tone], axis=1), fps

    def test_voice_activity_finds_the_long_gap_but_not_word_pauses(self):
        samples, fps = self._speech_with_gap()
        samples[int(fps * 0.5) : int(fps * 0.6)] = 0.0  # 0.1 s pause between words
        times, active = video._voice_activity(samples, fps)
        self.assertTrue(active[(times > 0.4) & (times < 0.7)].all())
        self.assertFalse(active[(times > 2.2) & (times < 2.8)].any())
        self.assertTrue(active[(times > 3.2) & (times < 4.8)].all())

    def test_gain_is_volume_under_voice_and_lifted_in_pauses(self):
        active = np.array([True] * 40 + [False] * 40 + [True] * 40)
        gains = video._ducking_gain_curve(active, 0.2)
        self.assertAlmostEqual(gains[10], 0.2)
        self.assertAlmostEqual(gains[60], 0.44)
        self.assertTrue(0.2 < gains[40] < 0.44)  # ramp, not a jump
        self.assertLessEqual(video._ducking_gain_curve(np.array([False] * 5), 0.6).max(), 0.8)

    def test_bgm_follows_the_voice(self):
        samples, fps = self._speech_with_gap()

        def voice_frame(t):
            index = np.clip((np.asarray(t) * fps).astype(int), 0, len(samples) - 1)
            return samples[index]

        voice = AudioClip(voice_frame, duration=5, fps=fps)
        music = AudioClip(lambda t: np.ones((np.size(t), 2)) if np.ndim(t) else np.ones(2), duration=5, fps=fps)
        ducked = video._apply_bgm_ducking(music, voice, 0.2)
        self.assertAlmostEqual(float(ducked.get_frame(1.0)[0]), 0.2, places=2)
        self.assertAlmostEqual(float(ducked.get_frame(2.5)[0]), 0.44, places=2)
        block = ducked.get_frame(np.array([1.0, 2.5]))
        self.assertEqual(block.shape, (2, 2))


if __name__ == "__main__":
    unittest.main()
