from unittest.mock import Mock, patch

import numpy as np

from app.models.schema import MaterialInfo, VideoConcatMode
from app.services import material, visual_search


def test_clip_score_prefers_a_subject_present_across_frames(tmp_path):
    path = tmp_path / "stock.mp4"
    path.touch()
    model = Mock()
    model.frames.return_value = np.array([[0.2, 0.35], [0.8, 0.1], [0.25, 0.20]])
    model.describe.side_effect = lambda caption: np.array([1, 0] if caption == "beaver" else [0, 1])
    score = visual_search.Matcher(model, "beaver").score(str(path), 5, "beaver swimming")
    assert score == visual_search.VisualScore(subject=0.25, scene=0.35)


def test_automatic_selection_prefers_the_clip_with_the_strongest_visual_match(tmp_path):
    assets = [
        MaterialInfo(
            provider="pixabay", url=f"https://stock.example/{name}.mp4", duration=5,
            source_info={"tags": "beaver, stream", "search_term": "beaver swimming", "asset_id": name},
        )
        for name in ("unrelated", "plausible", "swimming")
    ]
    matcher = Mock(subject="beaver", best_subject_score=0.0)
    scores = {
        "unrelated": visual_search.VisualScore(0.15, 0.19),
        "plausible": visual_search.VisualScore(0.26, 0.23),
        "swimming": visual_search.VisualScore(0.31, 0.34),
    }
    matcher.score.side_effect = lambda path, duration, scene: scores[path]

    with (
        patch.object(material.visual_search, "matcher", return_value=matcher),
        patch.object(material, "_search_videos_with_cache", return_value=assets),
        patch.object(material, "save_video", side_effect=lambda video_url, save_dir: video_url.split("/")[-1][:-4]),
        patch.object(material, "_persist_material_sources") as record,
    ):
        files = material.download_videos(
            "stock-vision-test", ["beaver swimming", "beaver gnawing"], source="pixabay",
            audio_duration=4, max_clip_duration=5, video_concat_mode=VideoConcatMode.sequential,
        )
    assert files == ["swimming"]
    assert matcher.score.call_count == 3
    assert record.call_args.args[1][0]["visual_match"] == {"subject": 0.31, "scene": 0.34}


def test_visual_check_keeps_script_order_and_skips_a_rejected_clip():
    items = [("first", MaterialInfo(duration=5), "a"), ("second", MaterialInfo(duration=5), "b"),
             ("third", MaterialInfo(duration=5), "c")]
    matcher = Mock(subject="beaver", best_subject_score=0.0)
    matcher.score.side_effect = [
        visual_search.VisualScore(0.27, 0.25),
        visual_search.VisualScore(0.15, 0.19),
        visual_search.VisualScore(0.32, 0.32),
    ]
    retained = material._review_stock_downloads(items, matcher, ordered=True)
    assert [row[0] for row in retained] == ["first", "third"]
    matcher.score.side_effect = None
    matcher.score.return_value = visual_search.VisualScore(0.24, 0.29)
    assert not material._review_stock_downloads([items[1]], matcher)


def test_retrying_the_first_shot_does_not_move_it_after_the_next_scene():
    def item(name: str) -> MaterialInfo:
        return MaterialInfo(
            provider="pexels", url=f"https://stock.example/{name}.mp4", duration=5,
            source_info={"asset_id": name},
        )

    terms = ["beaver swimming", "beaver gnawing"]
    candidates = {terms[0]: [item("wrong"), item("swimming")], terms[1]: [item("gnawing")]}
    matcher = Mock(subject="beaver", best_subject_score=0.0)
    matcher.score.side_effect = lambda path, duration, scene: visual_search.VisualScore(
        0.14 if path == "wrong" else 0.28, 0.25,
    )
    with (
        patch.object(material.visual_search, "matcher", return_value=matcher),
        patch.object(material, "_search_videos_with_cache",
                     side_effect=lambda **kwargs: candidates[kwargs["search_term"]]),
        patch.object(material, "save_video", side_effect=lambda video_url, save_dir: video_url.split("/")[-1][:-4]),
        patch.object(material, "_persist_material_sources") as persist,
    ):
        files = material.download_videos(
            "stock-vision-ordered", terms, source="pexels",
            audio_duration=9, max_clip_duration=5, match_script_order=True,
        )
    assert files == ["swimming", "gnawing"]
    assert [record["local_file"] for record in persist.call_args.args[1]] == files
