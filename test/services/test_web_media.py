import io
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from app.models.schema import MaterialInfo, VideoConcatMode
from app.services import material, material_upload, story, web_media


def test_pixabay_search_uses_the_subject_and_rejects_incidental_tags(tmp_path):
    def candidate(name, tags):
        return MaterialInfo(
            provider="pixabay",
            url=f"https://stock.example/{name}.mp4",
            duration=5,
            source_info={"tags": tags},
        )

    snake = candidate("snake", "snake, branch, tree, beaver")
    forest = candidate("forest", "trees, forest, leaves")
    beaver = candidate("beaver", "beaver, mammal, wood")
    terms = ["beaver listens to tree", "beaver gnawing bark", "beaver walking"]
    with (
        patch.object(material, "_search_videos_with_cache", side_effect=lambda **kw: (
            [beaver, snake] if kw["search_term"] == "beaver" else [snake, forest]
        )) as searches,
        patch.object(material, "save_video", return_value=str(tmp_path / "beaver.mp4")) as download,
        patch.object(material, "_persist_material_sources"),
    ):
        files = material.download_videos(
            "beaver-test", terms, source="pixabay",
            audio_duration=4, max_clip_duration=5, video_concat_mode=VideoConcatMode.sequential,
        )

    assert {call.kwargs["search_term"] for call in searches.call_args_list} == {*terms, "beaver"}
    assert files == [str(tmp_path / "beaver.mp4")]
    download.assert_called_once_with(video_url=beaver.url, save_dir="")


def test_commons_returns_only_supported_files_with_identified_licenses():
    def page(name, mime, index=1, license_name="Public domain", url="https://upload.wikimedia.org/a"):
        return {"title": f"File:{name}", "index": index, "imageinfo": [{
            "url": url,
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Sample",
            "thumburl": "https://thumb.wikimedia.org/preview",
            "mime": mime,
            "width": 800,
            "duration": 6 if mime == "application/ogg" else None,
            "size": 1200,
            "extmetadata": {"Artist": {"value": "<a>Someone</a>"}, "LicenseShortName": {"value": license_name}},
        }]}

    def response(_url, **kwargs):
        request = MagicMock()
        pages = (
            [page("Beavers.ogv", "application/ogg")] if "filetype:video" in kwargs["params"]["gsrsearch"]
            else [
                page("Denied.jpg", "image/jpeg", license_name="Unspecified"),
                page("Untrusted.jpg", "image/jpeg", url="https://elsewhere.example/a"),
                page("Second.png", "image/png", index=2),
                page("First.jpg", "image/jpeg", index=1),
            ]
        )
        request.__enter__.return_value.json.return_value = {"query": {"pages": pages}}
        return request

    with patch.object(web_media.requests, "get", side_effect=response) as get:
        results = web_media.search("Castor canadensis")
    assert [item.title for item in results] == ["Beavers.ogv", "First.jpg", "Second.png"]
    assert results[0].credit("/library/beavers.mp4")["creator"] == {"name": "Someone"}
    assert all(call.kwargs["params"]["gsrsearch"].startswith("Castor canadensis") for call in get.call_args_list)
    assert parse_qs(urlsplit(web_media.youtube_url("castor & tronco")).query) == {
        "search_query": ["castor & tronco"],
    }


def test_import_returns_a_valid_local_path_and_narrated_story_keeps_video(tmp_path):
    data = io.BytesIO()
    Image.new("RGB", (64, 64)).save(data, "PNG")
    with patch.object(material_upload, "uploaded_material_dir", return_value=str(tmp_path)):
        photo = web_media.import_file("photo.png", data)
    assert Path(photo).is_file()
    scene = {"id": "first", "image": "", "video": ""}
    story.save({"id": "web-scene", "scenes": [scene], "speech": "narrator"})
    story.use_scene_media("web-scene", "first", photo, {"license": "CC0"})
    assert story.get("web-scene")["scenes"][0]["image"] == photo

    story.save({"id": "web-video", "scenes": [dict(scene)], "speech": "narrator"})
    clip = tmp_path / "clip.mp4"
    clip.touch()  # the picker validates the bytes before calling the story service
    story.use_scene_media("web-video", "first", str(clip), {"license": "Public domain"})
    with patch.object(story, "generate_image") as draw:
        prepared = story.prepare("web-video", animated=True)
    draw.assert_not_called()
    assert prepared["scenes"][0]["video"] == str(clip)
    assert prepared["scenes"][0]["media_source"]["license"] == "Public domain"

    story.save({"id": "web-dialogue", "scenes": [dict(scene)], "speech": "characters"})
    with pytest.raises(story.StoryError):
        story.use_scene_media("web-dialogue", "first", str(clip), {})


def test_large_commons_image_is_ready_to_use_at_video_dimensions(tmp_path):
    result = web_media.Result(
        "Wide photo", "image", ".jpg", "https://upload.wikimedia.org/photo.jpg",
        "https://commons.wikimedia.org/wiki/File:Photo", "", "", "Public domain", "",
    )

    def download(_asset, path):
        Image.new("RGB", (3840, 2160)).save(path)

    with (
        patch.object(web_media, "_download", side_effect=download),
        patch.object(material_upload, "uploaded_material_dir", return_value=str(tmp_path)),
    ):
        photo = web_media.import_result(result)
    with Image.open(photo) as image:
        assert image.size == (1920, 1080)
