"""Edit mode: edited timelines, SRT round trips and the saved project."""
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.services import editor, video
from app.utils import utils


def _make_clip(path, color, seconds=4):
    subprocess.run(
        [
            video.get_ffmpeg_binary(), "-y", "-v", "error", "-f", "lavfi",
            "-i", f"color=c={color}:s=320x568:d={seconds}:r=30",
            "-pix_fmt", "yuv420p", path,
        ],
        check=True,
    )


def _make_audio(path, seconds=5):
    subprocess.run(
        [
            video.get_ffmpeg_binary(), "-y", "-v", "error", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={seconds}", path,
        ],
        check=True,
    )


class TestEditedTimeline(unittest.TestCase):
    def test_combine_follows_the_edited_order_and_reports_it(self):
        with tempfile.TemporaryDirectory() as folder:
            red, blue = os.path.join(folder, "red.mp4"), os.path.join(folder, "blue.mp4")
            audio = os.path.join(folder, "audio.mp3")
            _make_clip(red, "red")
            _make_clip(blue, "blue")
            _make_audio(audio, 5)
            timeline = [
                {"source": blue, "start": 1.0, "end": 3.0},
                {"source": red, "start": 0.0, "end": 2.0},
                {"source": blue, "start": 0.0, "end": 2.0},
            ]
            rendered = []
            output = os.path.join(folder, "combined.mp4")
            video.combine_videos(
                combined_video_path=output,
                video_paths=[],
                audio_file=audio,
                max_clip_duration=1,
                timeline=timeline,
                timeline_out=rendered,
            )
            self.assertTrue(os.path.isfile(output))
            self.assertEqual([item["source"] for item in rendered], [blue, red, blue])
            self.assertEqual((rendered[0]["start"], rendered[0]["end"]), (1.0, 3.0))
            # A one-second cap must not cut clips the user placed on purpose.
            self.assertAlmostEqual(rendered[0]["duration"], 2.0, places=1)

    def test_unreadable_sources_are_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            red = os.path.join(folder, "red.mp4")
            _make_clip(red, "red")
            items = video._timeline_items(
                [
                    {"source": os.path.join(folder, "missing.mp4"), "start": 0, "end": 2},
                    {"source": red, "start": 0, "end": 9},
                ]
            )
            self.assertEqual(len(items), 1)
            self.assertAlmostEqual(items[0].end_time, 4.0, places=1)
            with self.assertRaises(RuntimeError):
                video._timeline_items([{"source": "nope.mp4", "start": 0, "end": 2}])


class TestSrt(unittest.TestCase):
    def test_round_trip_sorts_and_drops_empty_cues(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "subtitle.srt")
            editor.write_srt(
                path,
                [
                    {"start": 3.5, "end": 5.25, "text": "segunda"},
                    {"start": 0.1, "end": 3.0, "text": "primera\nlínea"},
                    {"start": 6, "end": 7, "text": "   "},
                ],
            )
            cues = editor.read_srt(path)
            self.assertEqual([cue["text"] for cue in cues], ["primera\nlínea", "segunda"])
            self.assertEqual((cues[1]["start"], cues[1]["end"]), (3.5, 5.25))


class TestProject(unittest.TestCase):
    def setUp(self):
        self.task_id = "editor-test-task"
        self.folder = os.path.join(utils.storage_dir(), "tasks", self.task_id)
        os.makedirs(self.folder, exist_ok=True)
        with open(os.path.join(self.folder, "script.json"), "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "script": "Un guion.",
                    "hook_title": "Nadie te cuenta esto",
                    "downloaded_materials": [os.path.join(self.folder, "a.mp4")],
                    "params": {"video_subject": "café", "bgm_volume": 0.3},
                },
                handle,
            )
        video.save_timeline(
            os.path.join(self.folder, "timeline-1.json"),
            [{"source": "a.mp4", "start": 0, "end": 3, "duration": 3}],
        )
        editor.write_srt(os.path.join(self.folder, "subtitle.srt"), [{"start": 0, "end": 2, "text": "hola"}])

    def tearDown(self):
        import shutil

        shutil.rmtree(self.folder, ignore_errors=True)

    def test_first_load_shows_what_the_ai_made(self):
        project = editor.load_project(self.task_id)
        self.assertEqual(project["clips"], [{"source": "a.mp4", "start": 0.0, "end": 3.0}])
        self.assertEqual(project["subtitles"][0]["text"], "hola")
        self.assertEqual(project["hook_title"], "Nadie te cuenta esto")
        self.assertEqual(project["bgm_volume"], 0.3)

    def test_saved_edits_come_back(self):
        project = editor.load_project(self.task_id)
        project["clips"] = [
            {"source": "b.mp4", "start": 1, "end": 2.5},
            {"source": "a.mp4", "start": 0, "end": 0.2},  # too short, dropped
        ]
        project["subtitles"][0]["text"] = "hola editado"
        project["hook_title"] = "Otro título"
        editor.save_project(project)
        again = editor.load_project(self.task_id)
        self.assertEqual(again["clips"], [{"source": "b.mp4", "start": 1.0, "end": 2.5}])
        self.assertEqual(again["subtitles"][0]["text"], "hola editado")
        self.assertEqual(again["hook_title"], "Otro título")
        # The clips of the last render are still the AI's until a render runs.
        self.assertEqual(again["rendered_clips"][0]["source"], "a.mp4")

    def test_in_place_clip_edits_do_not_touch_the_rendered_copy(self):
        project = editor.load_project(self.task_id)
        project["clips"][0]["start"] = 1.0
        project["clips"].append({"source": "b.mp4", "start": 0, "end": 2})
        self.assertEqual(project["rendered_clips"], [{"source": "a.mp4", "start": 0.0, "end": 3.0}])

    def test_fingerprint_tracks_edits_and_renders(self):
        project = editor.load_project(self.task_id)
        self.assertFalse(editor.has_changes(project))  # the AI's video is current
        project["subtitles"][0]["text"] = "otro texto"
        self.assertTrue(editor.has_changes(project))
        project["subtitles"][0]["text"] = "hola"
        self.assertFalse(editor.has_changes(project))
        project["bgm_volume"] = 0.5
        self.assertTrue(editor.has_changes(project))

    def test_start_render_is_idempotent(self):
        project = editor.load_project(self.task_id)
        open(os.path.join(self.folder, "final-1.mp4"), "wb").close()
        with patch.object(editor, "render") as render:
            self.assertFalse(editor.start_render(project))  # nothing changed
            render.assert_not_called()
            project["hook_title"] = "Nuevo"
            with patch.object(editor.threading, "Thread") as thread:
                self.assertTrue(editor.start_render(project))
                thread.return_value.start.assert_called_once()
                # A second click while the first render runs starts nothing.
                self.assertFalse(editor.start_render(project))
                thread.return_value.start.assert_called_once()
        editor._renders.pop(self.task_id, None)

    def test_rejects_unsafe_task_ids(self):
        for task_id in ("../x", "a/b", "", "..", "a b"):
            with self.assertRaises(editor.EditorError):
                editor.load_project(task_id)

    def test_render_rejoins_clips_only_when_they_changed(self):
        project = editor.load_project(self.task_id)
        for name in ("audio.mp3", "combined-1.mp4"):
            open(os.path.join(self.folder, name), "wb").close()
        with patch.object(video, "combine_videos") as combine, patch.object(
            video, "generate_video"
        ) as final:
            editor.render(project)
            combine.assert_not_called()
            final.assert_called_once()
            project["clips"] = [{"source": "a.mp4", "start": 1, "end": 3}]
            combine.side_effect = lambda **kwargs: open(kwargs["combined_video_path"], "wb").close()
            editor.render(project)
            self.assertEqual(combine.call_args.kwargs["timeline"], project["clips"])
        saved = editor.load_project(self.task_id)
        self.assertEqual(saved["rendered_clips"], [{"source": "a.mp4", "start": 1.0, "end": 3.0}])
        self.assertEqual(saved["renders"], 2)
        self.assertFalse(editor.has_changes(saved))


if __name__ == "__main__":
    unittest.main()
