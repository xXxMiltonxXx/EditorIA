"""Tests for scaled search terms, crossfade concatenation and clip camera motion."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from moviepy import ColorClip

from app.services import llm, material, video


class TestSuggestedTermsAmount(unittest.TestCase):
    def test_short_scripts_keep_previous_counts(self):
        self.assertEqual(llm.suggested_terms_amount("Una frase.", False), 5)
        self.assertEqual(llm.suggested_terms_amount("Una frase.", True), 8)

    def test_amount_follows_sentence_count_with_caps(self):
        script = " ".join(f"Frase número {i}." for i in range(7))
        self.assertEqual(llm.suggested_terms_amount(script, False), 7)
        long_script = " ".join(f"Frase {i}." for i in range(30))
        self.assertEqual(llm.suggested_terms_amount(long_script, False), 10)
        self.assertEqual(llm.suggested_terms_amount(long_script, True), 14)


def _pixabay_hit(asset_id, tags, renditions):
    return {
        "id": asset_id,
        "duration": 8,
        "tags": tags,
        "videos": {
            name: {"width": w, "height": h, "url": f"https://example.com/{asset_id}-{name}.mp4"}
            for name, (w, h) in renditions.items()
        },
    }


def _search_pixabay(hits, term="coffee beans"):
    response = SimpleNamespace(
        status_code=200,
        headers={"content-type": "application/json"},
        text="",
        json=lambda: {"hits": hits},
    )
    with patch("app.services.material.requests.get", return_value=response), patch.dict(
        material.config.app, {"allow_cropped_stock_footage": True, "pixabay_api_keys": ["test-key"]}
    ):
        return material.search_videos_pixabay(
            term, minimum_duration=1, video_aspect=material.VideoAspect.portrait
        )


class TestPixabayFootageSelection(unittest.TestCase):
    def test_picks_smallest_rendition_that_fills_the_canvas(self):
        results = _search_pixabay(
            [
                _pixabay_hit(
                    "portrait",
                    "coffee",
                    {"large": (2160, 3840), "medium": (1080, 1920), "small": (720, 1280)},
                )
            ]
        )
        self.assertEqual([r.url for r in results], ["https://example.com/portrait-medium.mp4"])

    def test_cropped_clip_prefers_no_upscaling_then_sharpest(self):
        results = _search_pixabay(
            [
                _pixabay_hit("uhd", "coffee", {"large": (3840, 2160), "medium": (1920, 1080)}),
                _pixabay_hit("hd", "coffee", {"medium": (1920, 1080), "small": (1280, 720)}),
            ]
        )
        self.assertEqual(
            [r.url for r in results],
            ["https://example.com/uhd-large.mp4", "https://example.com/hd-medium.mp4"],
        )

    def test_drops_clips_with_unrelated_tags_when_enough_match(self):
        hits = [
            _pixabay_hit(f"coffee{i}", "coffee, beans, roast", {"medium": (1080, 1920)})
            for i in range(3)
        ] + [_pixabay_hit("lizard", "lizard, reptile, nature", {"medium": (1080, 1920)})]
        urls = [r.url for r in _search_pixabay(hits)]
        self.assertEqual(len(urls), 3)
        self.assertNotIn("https://example.com/lizard-medium.mp4", urls)

    def test_keeps_everything_when_few_clips_match(self):
        hits = [
            _pixabay_hit("coffee", "coffee", {"medium": (1080, 1920)}),
            _pixabay_hit("lizard", "lizard", {"medium": (1080, 1920)}),
        ]
        urls = [r.url for r in _search_pixabay(hits)]
        self.assertEqual(urls[0], "https://example.com/coffee-medium.mp4")
        self.assertEqual(len(urls), 2)


class TestSubjectTagFilter(unittest.TestCase):
    def _item(self, tags):
        item = material.MaterialInfo()
        item.url = f"https://example.com/{tags}.mp4"
        item.source_info = {"provider": "pixabay", "tags": tags} if tags else {}
        return item

    def test_subject_words_are_shared_by_half_the_terms(self):
        terms = ["coffee beans roasting", "barista making espresso", "coffee plant in bloom"]
        self.assertEqual(material._subject_words(terms), {"coffee"})
        self.assertEqual(material._subject_words(["coffee beans"]), set())

    def test_drops_clips_not_tagged_with_the_subject(self):
        items = [self._item(f"coffee, cup {i}") for i in range(3)] + [
            self._item("dandelion, flower, plant")
        ]
        kept = material._filter_by_subject_tags(items, {"coffee"})
        self.assertEqual(len(kept), 3)
        self.assertTrue(all("coffee" in item.source_info["tags"] for item in kept))

    def test_untagged_providers_and_thin_results_pass_through(self):
        untagged = [self._item("") for _ in range(4)]
        self.assertEqual(material._filter_by_subject_tags(untagged, {"coffee"}), untagged)
        thin = [self._item("coffee"), self._item("lizard")]
        self.assertEqual(material._filter_by_subject_tags(thin, {"coffee"}), thin)

    def test_cache_keeps_cropped_flag_and_tags(self):
        from app.services import material_cache

        item = self._item("coffee, beans")
        item.provider = "pixabay"
        item.source_info["cropped_to_aspect"] = True
        cached = material_cache._cached_source_info(item)
        self.assertIs(cached["cropped_to_aspect"], True)
        self.assertEqual(cached["tags"], "coffee, beans")


class TestCrossfadeFilter(unittest.TestCase):
    def test_overlap_is_capped_by_shortest_clip(self):
        self.assertEqual(video._crossfade_overlap([3.0]), 0.0)
        self.assertEqual(video._crossfade_overlap([3.0, 3.0]), 0.5)
        self.assertEqual(video._crossfade_overlap([3.0, 0.6]), 0.3)

    def test_crossfaded_duration_subtracts_one_overlap_per_join(self):
        self.assertAlmostEqual(video._crossfaded_duration([3.0, 3.0, 3.0], 0.5), 8.0)

    def test_filter_offsets_follow_the_overlapped_timeline(self):
        graph = video._build_crossfade_filter([3.0, 2.0, 3.0], 0.5)
        self.assertIn("[v0][v1]xfade=transition=fade:duration=0.500:offset=2.500[x1]", graph)
        # Second join: 2.5 + 2.0 = 4.5 into the timeline, minus the overlap.
        self.assertIn("[x1][v2]xfade=transition=fade:duration=0.500:offset=4.000[x2]", graph)
        self.assertTrue(graph.endswith("[vout]"))


class TestVideoMotion(unittest.TestCase):
    def _gradient_clip(self):
        frame = np.tile(np.arange(64, dtype=np.uint8), (36, 1))
        frame = np.stack([frame] * 3, axis=-1)
        return ColorClip(size=(64, 36), color=(0, 0, 0), duration=2).with_updated_frame_function(
            lambda t: frame
        )

    def test_zoom_in_starts_unchanged_and_ends_magnified(self):
        clip = self._gradient_clip()
        moved = video._apply_video_motion(clip, zoom_amount=0.5)
        start = moved.get_frame(0)
        end = moved.get_frame(2)
        self.assertEqual(start.shape, (36, 64, 3))
        np.testing.assert_allclose(start, clip.get_frame(0), atol=1)
        # Zooming into the centre narrows the visible gradient range.
        self.assertLess(int(end[18, -1, 0]) - int(end[18, 0, 0]), 63)

    def test_zoom_out_reverses_direction(self):
        clip = self._gradient_clip()
        moved = video._apply_video_motion(clip, zoom_out=True, zoom_amount=0.5)
        np.testing.assert_allclose(moved.get_frame(2), clip.get_frame(0), atol=1)


if __name__ == "__main__":
    unittest.main()
