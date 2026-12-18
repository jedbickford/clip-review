"""Tests for clip_review.py. Run: python3 -m unittest discover -s tests -v
The end-to-end test needs ffmpeg on PATH and is skipped without it."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import clip_review as cr  # noqa: E402

VTT = """WEBVTT

1
00:00:01.000 --> 00:00:03.500
<v Jed>Make this button green.

00:00:06.000 --> 00:00:08.000 align:start
Second line
continues here.

NOTE a comment block

01:00:00.000 --> 01:00:02.000
After an hour.
"""


class UrlTests(unittest.TestCase):
    def test_accepts_share_links(self):
        self.assertEqual(cr.get_clip_id("https://zoom.us/clips/share/Ab_c-1.2"), "Ab_c-1.2")
        self.assertEqual(cr.get_clip_id("https://us06web.zoom.us/clips/share/XYZ/"), "XYZ")

    def test_rejects_other_links(self):
        for url in ("http://zoom.us/clips/share/a", "https://zoom.us.evil.com/clips/share/a",
                    "https://evilzoom.us/clips/share/a", "https://zoom.us/rec/share/a",
                    "https://user:pw@zoom.us/clips/share/a", "https://zoom.us:8443/clips/share/a",
                    "https://zoom.us/clips/share/a/b", "--exec=x"):
            with self.assertRaises(ValueError, msg=url):
                cr.get_clip_id(url)

    def test_clip_ref_hides_the_token(self):
        ref = cr.clip_ref("SecretShareToken")
        self.assertEqual(len(ref), 8)
        self.assertNotIn("Secret", ref)


class SourceTests(unittest.TestCase):
    def test_links(self):
        loom = "0123456789abcdef0123456789abcdef"
        self.assertEqual(cr.classify_source(f"https://www.loom.com/share/{loom}"), ("loom", loom))
        self.assertEqual(cr.classify_source(f"https://loom.com/embed/{loom}?sid=1"), ("loom", loom))
        self.assertEqual(cr.classify_source("https://us02web.zoom.us/clips/share/Ab-1"), ("zoom", "Ab-1"))
        for url in ("https://example.com/video.mp4", "http://www.loom.com/share/" + loom,
                    "https://www.loom.com/share/short", "https://loom.com.evil.io/share/" + loom,
                    "https://www.loom.com/looms/videos", "file:///etc/passwd",
                    "https://zoom.us/rec/share/abc"):
            with self.assertRaises(ValueError, msg=url):
                cr.classify_source(url)

    def test_file_and_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            old, new, other = folder / "old.mp4", folder / "New Take.MOV", folder / "notes.txt"
            for index, item in enumerate((old, new, other)):
                item.write_bytes(b"x")
                os.utime(item, (1000 + index, 1000 + index))
            (folder / ".hidden.mp4").write_bytes(b"x")
            self.assertEqual(cr.classify_source(str(old)), ("file", old))
            self.assertEqual(cr.classify_source(str(folder)), ("file", new))   # newest video
            empty = folder / "empty"
            empty.mkdir()
            with self.assertRaises(ValueError):
                cr.classify_source(str(empty))
            with self.assertRaises(ValueError):
                cr.classify_source(str(folder / "missing.mp4"))

    def test_downloaded_subtitles_prefers_english(self):
        with tempfile.TemporaryDirectory() as temp:
            video = Path(temp) / "clip.mp4"
            for name in ("clip.de.vtt", "clip.en-US.vtt", "clip.title", "other.en.vtt"):
                (Path(temp) / name).write_text("x")
            self.assertEqual([p.name for p in cr.downloaded_subtitles(video)],
                             ["clip.en-US.vtt", "clip.de.vtt"])


class VttTests(unittest.TestCase):
    def write(self, text):
        handle = tempfile.NamedTemporaryFile("w", suffix=".vtt", delete=False, encoding="utf-8")
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)

    def test_parses_cues(self):
        cues = cr.read_vtt(self.write(VTT))
        self.assertEqual([c["start"] for c in cues],
                         ["00:00:01.000", "00:00:06.000", "01:00:00.000"])
        self.assertEqual(cues[0]["text"], "Make this button green.")   # speaker tag removed
        self.assertEqual(cues[1]["text"], "Second line\ncontinues here.")
        self.assertEqual(cr.as_seconds(cues[2]["start"]), 3600)

    def test_windows_line_endings_and_bom(self):
        cues = cr.read_vtt(self.write("\ufeff" + VTT.replace("\n", "\r\n")))
        self.assertEqual(len(cues), 3)

    def test_rejects_non_vtt_and_empty(self):
        with self.assertRaises(ValueError):
            cr.read_vtt(self.write("1\n00:00:01,000 --> 00:00:02,000\nsrt\n"))
        with self.assertRaises(ValueError):
            cr.read_vtt(self.write("WEBVTT\n\n"))

    def test_round_trip(self):
        cues = [{"start": cr.vtt_time(1.25), "end": cr.vtt_time(3725.5), "text": "hello"}]
        path = self.write("")
        cr.write_vtt(path, cues)
        self.assertEqual(cr.read_vtt(path), cues)
        self.assertEqual(cues[0]["end"], "01:02:05.500")


class FrameTests(unittest.TestCase):
    def test_still_screen_keeps_first_and_heartbeat(self):
        still = bytes(100)
        kept = cr.pick_seconds([still] * 25)
        self.assertEqual([k["seconds"] for k in kept], [0, 5, 10, 15, 20])

    def test_change_is_kept_and_slow_drift_adds_up(self):
        a, b = bytes(1000), bytes([200] * 10 + [0] * 990)
        self.assertEqual([k["seconds"] for k in cr.pick_seconds([a, a, b, b, a])], [0, 2, 4])
        drift = [bytes([i * 5] * 1000) for i in range(6)]      # 5 per second, under CELL_DELTA
        self.assertEqual([k["seconds"] for k in cr.pick_seconds(drift)], [0, 3])

    def test_keep_all_and_missing_thumbnail(self):
        self.assertEqual(len(cr.pick_seconds([bytes(10)] * 4, keep_all=True)), 4)
        self.assertEqual([k["seconds"] for k in cr.pick_seconds([bytes(10), None, bytes(10)])],
                         [0, 1, 2])

    def test_frames_for_uses_the_frame_already_on_screen(self):
        frames = [{"seconds": s, "timestamp": cr.format_time(s), "file": f"frames/{s}.jpg"}
                  for s in (0, 4, 5, 9, 30)]
        pick = lambda a, b: [f["seconds"] for f in cr.frames_for(frames, a, b)]  # noqa: E731
        self.assertEqual(pick(6.2, 7.9), [5, 9])     # 5 is what was on screen; 9 = end + 1
        self.assertEqual(pick(4.0, 5.0), [4, 5])
        self.assertEqual(pick(40, 41), [30])
        self.assertEqual(pick(0, 0.5), [0])


class StorageTests(unittest.TestCase):
    def test_prune_removes_only_old_media(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            now = 1_800_000_000
            for name, age_days in (("clip-old", 8), ("clip-new", 6)):
                folder = root / name
                (folder / "frames").mkdir(parents=True)
                (folder / "frames" / "00-00-00.jpg").write_bytes(b"x")
                (folder / "audio.m4a").write_bytes(b"x")
                (folder / "review.md").write_text("keep me")
                (folder / "timeline.md").write_text("keep me")
                cr.write_json(folder / "manifest.json",
                              {"created_epoch": now - age_days * 86400, "media_removed": None})
            (root / "not-a-review" / "frames").mkdir(parents=True)
            (root / "clip-broken").mkdir()
            (root / "clip-broken" / "manifest.json").write_text("{not json")
            self.assertEqual(cr.prune(root, 7, now=now), ["clip-old"])
            self.assertFalse((root / "clip-old" / "frames").exists())
            self.assertFalse((root / "clip-old" / "audio.m4a").exists())
            self.assertEqual((root / "clip-old" / "review.md").read_text(), "keep me")
            self.assertTrue((root / "clip-old" / "timeline.md").exists())
            self.assertTrue((root / "clip-new" / "frames" / "00-00-00.jpg").exists())
            self.assertTrue((root / "not-a-review" / "frames").exists())
            self.assertTrue(json.loads((root / "clip-old" / "manifest.json").read_text())["media_removed"])
            self.assertEqual(cr.prune(root, 7, now=now), [])          # second pass does nothing

    def test_slug(self):
        self.assertEqual(cr.slug("Buyer Dashboard: fix the  Totals row!"), "buyer-dashboard-fix-the-totals-row")
        self.assertEqual(cr.slug("../../etc"), "etc")
        self.assertEqual(cr.slug(None), "")

    def test_changed_area(self):
        size = cr.GRID_W * cr.GRID_H
        before, after = bytearray(size), bytearray(size)
        for row in range(45, 54):                  # a block in the right half, lower middle
            for column in range(120, 136):
                after[row * cr.GRID_W + column] = 200
        self.assertEqual(cr.changed_area(bytes(before), bytes(after)),
                         {"left": 75, "right": 85, "top": 50, "bottom": 60})
        self.assertIsNone(cr.changed_area(None, bytes(after)))
        self.assertIsNone(cr.changed_area(bytes(before), bytes(before)))


class SettingsTests(unittest.TestCase):
    def test_reads_only_known_keys_and_env_wins(self):
        with tempfile.TemporaryDirectory() as temp:
            env = Path(temp) / ".env"
            env.write_text("# note\nexport CLIP_REVIEW_DIR='/data/clips'  # trailing\n"
                           "ZOOM_ACCOUNT_ID=abc\nOTHER=zzz\nZOOM_CLIENT_ID=two words\n")
            old = dict(os.environ)
            try:
                for key in cr.CONFIG:
                    os.environ.pop(key, None)
                os.environ["CLIP_REVIEW_ENV_FILE"] = str(env)
                os.environ["ZOOM_ACCOUNT_ID"] = "from-env"
                settings = cr.read_settings()
            finally:
                os.environ.clear()
                os.environ.update(old)
        self.assertEqual(settings["CLIP_REVIEW_DIR"], "/data/clips")
        self.assertEqual(settings["ZOOM_ACCOUNT_ID"], "from-env")
        self.assertEqual(settings["ZOOM_CLIENT_ID"], "")
        self.assertNotIn("OTHER", settings)

    def test_redact(self):
        self.assertEqual(cr.redact("ERROR: https://zoom.us/clips/share/TOK failed",
                                   "https://zoom.us/clips/share/TOK", "TOK"),
                         "ERROR: [redacted] failed")


def jpeg_width(path):
    data = Path(path).read_bytes()
    index = 2
    while index < len(data):
        marker, length = data[index + 1], int.from_bytes(data[index + 2:index + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[index + 7:index + 9], "big")
        index += 2 + length
    raise ValueError("no size in JPEG")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not on PATH")
class EndToEndTests(unittest.TestCase):
    def test_local_video_and_vtt(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            video = temp / "in.mp4"
            # 12 s: blue for 5 s, then red for 7 s, with a tone as the audio track.
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error",
                 "-f", "lavfi", "-i", "color=c=blue:s=1920x1080:d=5:r=10",
                 "-f", "lavfi", "-i", "color=c=red:s=1920x1080:d=7:r=10",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                 "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                 "-map", "[v]", "-map", "2:a", "-pix_fmt", "yuv420p", str(video)], check=True)
            vtt = temp / "in.vtt"
            vtt.write_text(VTT.split("01:00:00")[0], encoding="utf-8")
            out = temp / "out"
            script = Path(cr.__file__)
            result = subprocess.run(
                [sys.executable, str(script), "--video", str(video), "--vtt", str(vtt),
                 "--out", str(out)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            folder = Path(summary["manifest"]).parent
            manifest = json.loads(Path(summary["manifest"]).read_text())
            timeline = json.loads((folder / "timeline.json").read_text())
            self.assertEqual(manifest["transcript_source"], "supplied_webvtt")
            self.assertEqual(manifest["sampled_seconds"], 12)
            self.assertEqual([f["seconds"] for f in timeline["frames"]], [0, 5, 10])
            self.assertIsNone(manifest["audio"])            # transcript present: no audio kept
            self.assertFalse((folder / "audio.m4a").exists())
            self.assertRegex(folder.name, r"^clip-\d{8}-\d{6}-in-local$")
            self.assertEqual([p.suffix for p in folder.rglob("*") if p.suffix in (".mp4", ".mov")], [])
            self.assertEqual(timeline["frames"][1]["changed_area"],
                             {"left": 0, "right": 100, "top": 0, "bottom": 100})
            self.assertIn("## Where the screen changed", (folder / "timeline.md").read_text())
            for frame in timeline["frames"]:
                self.assertTrue((folder / frame["file"]).is_file())
            self.assertEqual(timeline["cues"][0]["frames"],
                             ["frames/00-00-00.jpg", "frames/00-00-05.jpg"])   # 5 = cue end + 1 s
            self.assertEqual(timeline["cues"][1]["frames"],
                             ["frames/00-00-05.jpg"])
            self.assertEqual(jpeg_width(folder / "frames/00-00-00.jpg"), 1600)   # shrunk from 1920
            self.assertIn("frames/00-00-05.jpg", (folder / "timeline.md").read_text())

    def test_folder_source_with_vtt_beside_the_video(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            inbox = temp / "inbox"
            inbox.mkdir()
            video = inbox / "Checkout feedback.mp4"
            subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
                 "-i", "color=c=green:s=640x360:d=4:r=10", "-pix_fmt", "yuv420p", str(video)],
                check=True)
            (inbox / "Checkout feedback.vtt").write_text(VTT.split("00:00:06")[0], encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(Path(cr.__file__)), str(inbox), "--out", str(temp / "out")],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads(Path(json.loads(result.stdout)["manifest"]).read_text())
            self.assertEqual(manifest["transcript_source"], "webvtt_beside_video")
            self.assertEqual(manifest["source"], "file")
            self.assertEqual(manifest["title"], "Checkout feedback")
            self.assertTrue(video.is_file())               # the original is left alone

    def test_failure_leaves_no_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            bad = Path(temp) / "bad.mp4"
            bad.write_text("not a video")
            out = Path(temp) / "out"
            result = subprocess.run(
                [sys.executable, str(Path(cr.__file__)), "--video", str(bad), "--out", str(out),
                 "--no-speech-recognition"], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(out.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
