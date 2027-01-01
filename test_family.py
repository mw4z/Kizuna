"""Family audit: detection grouping, shot snapping, the held queue cycle, and a real blur render on a tiny film."""
import os
os.environ.setdefault("KIZUNA_SUBTITLE_LANGUAGE", "ar")
import json
from pathlib import Path
import subprocess
import time
import types
import unittest
from unittest.mock import patch

import family
import library_processing as lp
import stremio as s
from test_audit import Sandbox

REAL_POPEN = subprocess.Popen


def row(t, strength=0.3, **p):
    r = {"t": t}
    for g in family.KINDS:
        r[g], r[g + "_abs"] = p.get(g, 0.0), strength
    return r


class Detection(unittest.TestCase):
    # rules from The Town calibration (2026-11-27): a strong frame starts a scene, nearby weaker frames support it
    def test_a_scene_needs_a_strong_frame_and_support(self):
        rows = [row(10, kiss=.4), row(10.5, kiss=.9), row(11, kiss=.5),           # a kiss: strong frame + support
                row(30, kiss=.97),                                                 # one strong frame alone: a passing face
                row(50, kiss=.5), row(50.5, kiss=.55),                             # support but never strong
                row(70, revealing=.7), row(71, revealing=.4)]                      # revealing, same rule
        got = family.scenes(rows)
        self.assertEqual([(x["from"], x["to"], x["kinds"]) for x in got], [(10, 11, ["kiss"]), (70, 71, ["revealing"])])

    def test_one_clear_nudity_frame_is_enough_and_weak_matches_never_count(self):
        # The Town 13:01: the strip-club shot was a single frame; the end credits won the softmax with nothing matching
        rows = [row(781, nudity=.99), row(7195, nudity=.9, strength=.15), row(7196, nudity=.8, strength=.15)]
        self.assertEqual([(x["from"], x["kinds"]) for x in family.scenes(rows)], [(781, ["nudity"])])

    def test_kinds_at_the_same_moment_are_one_scene(self):
        rows = [row(908, kiss=.9), row(909, kiss=.8, revealing=.7), row(910, revealing=.5)]
        got = family.scenes(rows)
        self.assertEqual([(x["from"], x["to"], x["kinds"]) for x in got], [(908, 910, ["kiss", "revealing"])])

    def test_a_scene_is_widened_to_its_whole_shot(self):
        # The Town 49:4x: the kiss shot starts at the 49:42.44 cut although the first flagged frame is 49:46
        with patch.object(family, "cuts", return_value=[2961.9, 2977.0, 2982.438, 2992.865, 3000.9]):
            self.assertEqual(family.shot_range("v", 2986.0, 2992.0), (2982.433, 2992.86))
        with patch.object(family, "cuts", return_value=[]):                    # no cut found: padded, never trimmed
            self.assertEqual(family.shot_range("v", 100.0, 104.0), (97.995, 105.995))

    def test_the_shots_before_and_after_are_never_blurred(self):
        # Hotel Mumbai 2026-12-25: 8 s of hotel desk were blurred before the 23:48.72 cut, and a clean shot after 5:06.89
        with patch.object(family, "cuts", return_value=[1421.17, 1428.72, 1437.64, 1439.23, 1443.11]):
            self.assertEqual(family.shot_range("v", 1429.0, 1443.0), (1428.715, 1443.105))
        with patch.object(family, "cuts", return_value=[300.3, 306.89, 307.89]):
            self.assertEqual(family.shot_range("v", 304.0, 306.5), (300.295, 306.885))

    def test_a_scanned_frame_is_the_picture_on_screen_at_its_time(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:                              # black, white from the cut at 1.2 s
            v = os.path.join(d, "v.mkv")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=black:s=64x36:r=25:d=1.2", "-f", "lavfi",
                            "-i", "color=white:s=64x36:r=25:d=1.8", "-filter_complex", "concat", "-c:v", "mpeg4", v], check=True)
            white = [i / family.FPS for i, a in family._frames(v) if a[180, 320].mean() > 128]
        self.assertEqual(white[0], 1.5)                                       # at 1.0 s the picture is still black

    def test_overlapping_keyframe_spans_merge(self):
        with patch.object(family, "clean_keys", return_value=[0, 10, 20, 30, 40, 50]):
            spans = family.plan("v", [(12, 15), (18, 19), (42, 44)])
        self.assertEqual([(x["k1"], x["k2"], x["blur"]) for x in spans],
                         [(10, 20, [[12, 15], [18, 19]]), (40, 50, [[42, 44]])])


class HeldCycle(Sandbox):
    """A download with the family audit is never published before the user approves the result."""
    def setUp(self):
        super().setUp()
        self.root = patch.object(lp, "ROOT", Path(self.tmp, "processing"))
        self.root.start()
        self.dest = Path(self.lib, "Film.mkv")
        self.key = lp.key_for(self.dest)
        self.folder = lp.ROOT / self.key
        self.folder.mkdir(parents=True)
        (self.folder / "media.mkv").write_bytes(b"prepared film")
        self.record = {"source": str(self.folder / "x.part"), "destination": str(self.dest), "manual": False, "status": "running",
                       "stage": "", "metadata": {"type": "movie", "family": True}, "backup": "b", "input_signature": [1, 1]}
        lp.save_record(self.key, dict(self.record))

    def tearDown(self):
        self.root.stop()
        super().tearDown()

    def fake_worker(self, *a, **k):
        args = a[0]
        phase = args[3]
        if phase == "scan":
            (self.folder / "review.json").write_text(json.dumps({"scenes": [
                {"id": 0, "from": 10, "to": 14, "kinds": ["kiss"], "peak": .9, "decision": None, "image": "scene0.jpg"},
                {"id": 1, "from": 50, "to": 52, "kinds": ["revealing"], "peak": .7, "decision": None, "image": "scene1.jpg"}],
                "added": []}), encoding="utf-8")
        else:
            (self.folder / "family-work").mkdir(exist_ok=True)
            (self.folder / "family-work" / "family.mkv").write_bytes(b"edited film")
            (self.folder / "proof.jpg").write_bytes(b"jpg")
        (self.folder / "family-result.json").write_text('{"ok": true}', encoding="utf-8")
        return types.SimpleNamespace(returncode=0, stderr="")

    def fake_popen(self, *a, **k):
        if not any(str(x).endswith("family_worker.py") for x in a[0]):
            return REAL_POPEN(*a, **k)                    # ffprobe (scene length checks) still runs for real
        test = self

        class Proc:
            pid = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def wait(self, timeout=None):
                return test.fake_worker(*a, **k).returncode
        return Proc()

    def test_review_apply_proof_approve_release(self):
        published = []
        with patch.object(lp.subprocess, "Popen", side_effect=self.fake_popen), \
                patch.object(lp, "publish", side_effect=lambda k, r, f: published.append((f / "media.mkv").read_bytes()) or r.update(status="done")):
            record = dict(lp.read()[self.key])
            lp.save_record(self.key, record)
            # the subtitle worker finished: instead of publishing, the title is held and scanned
            (self.folder / "result.json").write_text('{"ready": true, "stage": "ok"}', encoding="utf-8")
            record.update(status="family", family={"phase": "scan", "result": {"ready": True, "stage": "ok"}, "source": "media.mkv"})
            lp.family_step(self.key, record)
            self.assertEqual(lp.read()[self.key]["family"]["phase"], "review")
            self.assertEqual(published, [])
            with patch.object(lp, "process_record") as proc:                    # held for the user: the queue leaves it
                lp.poll({})
            proc.assert_not_called()
            with self.assertRaises(s.UserError):
                lp.family_apply(self.key)                                         # scenes still undecided
            lp.family_decide(self.key, 0, "blur")
            lp.family_decide(self.key, 1, "keep")
            with self.assertRaises(s.UserError):
                lp.family_add(self.key, 30, 20)                                   # end before start
            lp.family_add(self.key, 70, 75)
            self.assertEqual(lp.family_apply(self.key)["phase"], "render")
            lp.family_step(self.key, lp.read()[self.key])
            self.assertEqual(lp.family_review(self.key)["phase"], "proof")
            self.assertEqual(published, [])                                       # still nothing in the library
            lp.family_back(self.key)                                              # rejected: edit discarded
            self.assertFalse((self.folder / "family-work").exists())
            lp.family_apply(self.key)
            lp.family_step(self.key, lp.read()[self.key])
            lp.family_approve(self.key)
            lp.family_step(self.key, lp.read()[self.key])
        self.assertEqual(published, [b"edited film"])                             # the approved edit, nothing else
        self.assertEqual(lp.read()[self.key]["status"], "done")
        self.assertTrue(lp.read()[self.key]["family_released"])

    def held(self, phase, **extra):
        record = dict(lp.read()[self.key], status="family", retry_at=0,
                      family={"phase": phase, "result": {"ready": True, "stage": "ok"}, "source": "media.mkv"})
        record.update(extra)
        lp.save_record(self.key, record)
        return record

    def test_failed_render_goes_back_to_the_review_with_the_reason(self):
        def failing(*a, **k):
            (self.folder / "family-result.json").write_text('{"ok": false, "error": "RuntimeError: no clean keyframe"}', encoding="utf-8")
            return types.SimpleNamespace(returncode=1)
        (self.folder / "review.json").write_text('{"scenes": [], "added": [{"from": 1, "to": 2}]}', encoding="utf-8")
        with patch.object(self, "fake_worker", side_effect=failing), \
                patch.object(lp.subprocess, "Popen", side_effect=self.fake_popen):
            lp.family_step(self.key, self.held("render"))
        record = lp.read()[self.key]
        self.assertEqual((record["family"]["phase"], record["retry_at"]), ("review", None))   # not retried forever
        self.assertIn("no clean keyframe", lp.family_review(self.key)["error"])
        with patch.object(lp, "_duration", return_value=100.0):
            with self.assertRaises(s.UserError):
                lp.family_add(self.key, 95, 120)                                  # past the end: never renderable
            lp.family_add(self.key, 90, 99)

    def test_published_family_title_is_done_after_a_crash(self):
        self.dest.write_bytes(b"edited film")
        lp.save_record(self.key, dict(self.held("release"), published_signature=lp.signature(self.dest)))
        with patch.object(lp.subprocess, "Popen") as popen:
            lp.process_record(self.key, lp.read()[self.key])
        popen.assert_not_called()
        self.assertEqual(lp.read()[self.key]["status"], "done")              # not "Destination already exists" forever

    def test_family_work_runs_on_its_own_thread_and_never_twice(self):
        self.held("scan")
        seen = []
        with patch.object(lp, "process_record", side_effect=lambda k, r: seen.append(lp._processor.locked())):
            lp.poll({})
            for t in [t for t in __import__("threading").enumerate() if t.name == "family"]:
                t.join(5)
        self.assertEqual(seen, [False])                                       # the subtitle queue was never blocked
        with patch.object(lp, "_family_worker_alive", return_value=True), patch.object(lp.subprocess, "Popen") as popen:
            lp.family_step(self.key, lp.read()[self.key])                     # a worker survived a watcher restart
        popen.assert_not_called()

    def test_check_now_and_discard_work_for_a_held_title(self):
        self.held("render", retry_at=time.time() + 3600)
        lp.retry(self.key)
        self.assertEqual(lp.read()[self.key]["retry_at"], 0)
        lp.cancel(self.key)
        self.assertEqual(lp.read()[self.key]["status"], "cancelled")
        self.assertFalse(self.folder.exists())                                # its space is freed

    def test_nothing_to_blur_releases_the_film_unchanged(self):
        published = []
        with patch.object(lp.subprocess, "Popen", side_effect=self.fake_popen), \
                patch.object(lp, "publish", side_effect=lambda k, r, f: published.append((f / "media.mkv").read_bytes()) or r.update(status="done")):
            record = dict(lp.read()[self.key], status="family",
                          family={"phase": "scan", "result": {"ready": True, "stage": "ok"}, "source": "media.mkv"})
            lp.save_record(self.key, record)
            lp.family_step(self.key, record)
            lp.family_decide(self.key, 0, "keep")
            lp.family_decide(self.key, 1, "keep")
            self.assertEqual(lp.family_apply(self.key)["phase"], "release")
            lp.family_step(self.key, lp.read()[self.key])
        self.assertEqual(published, [b"prepared film"])


class Api(unittest.TestCase):
    """Through the real status server: the pages send JSON true/false and numbers, which must reach the code."""
    def setUp(self):
        import threading
        import status
        from http.server import ThreadingHTTPServer
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), status.make_handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/stremio/"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, action, data):
        import urllib.request
        req = urllib.request.Request(self.base + action, data=json.dumps(data).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-MyAnimeWatcher": s.TOKEN})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:                                      # refusals carry {"error": ...}
            return json.loads(e.read())

    def test_family_checkbox_and_scene_times_get_through(self):
        with patch.object(s, "start_download", return_value={"ok": True}) as download:
            self.assertNotIn("error", self.post("download", {"key": "k", "audio": "0", "subtitle": "", "library": "Movies",
                                                             "family": True}))
        self.assertIs(download.call_args.kwargs["family"], True)
        with patch.object(lp, "family_add", return_value={"ok": True}) as add:
            self.assertNotIn("error", self.post("family-add", {"key": "a" * 64, "start": 2984.5, "end": 2993}))
        self.assertEqual(add.call_args.args[1:], (2984.5, 2993))
        for bad in ([1, 2], {"x": 1}):                                           # lists and objects stay refused
            self.assertEqual(self.post("download", {"key": bad})["error"], "Invalid selection.")


class Views(unittest.TestCase):
    def test_full_width_of_a_letterboxed_frame_is_scored(self):
        import numpy as np
        a = np.zeros((360, 640, 3), np.uint8)
        a[46:314] = 120                                                          # 2.39:1 picture between black bars
        v = family.views(a)
        self.assertIs(v[0], a)                                                   # CLIP's own view stays first
        self.assertEqual([x.shape[:2] for x in v[1:]], [(268, 268)] * 4)         # bars trimmed, picture-height squares
        self.assertTrue(all(x.min() == 120 for x in v[1:]))
        a[46:314, -10:] = 200                                                    # the right edge is inside the last square
        self.assertEqual(family.views(a)[-1][:, -1].min(), 200)
        dark = np.zeros((360, 640, 3), np.uint8)
        dark[170:190] = 90                                                       # a night frame: nothing trimmed
        self.assertEqual([x.shape[:2] for x in family.views(dark)[1:]], [(360, 360)] * 4)


class DolbyVision(unittest.TestCase):
    def test_only_profile_8_is_edited_and_never_with_its_layer(self):
        with patch.object(family, "dovi_profile", return_value=None):
            self.assertEqual(family.without_dolby_vision("film.mkv", "work"), "film.mkv")   # plain HDR10/SDR untouched
        with patch.object(family, "dovi_profile", return_value=5):
            with self.assertRaises(RuntimeError):
                family.without_dolby_vision("film.mkv", "work")                             # no HDR10 base: refused
        calls = []
        with patch.object(family, "dovi_profile", side_effect=[8, None]), \
                patch.object(family.subprocess, "run", side_effect=lambda cmd, **k: calls.append(cmd)):
            plain = family.without_dolby_vision("film.mkv", "work")
        self.assertIn("dovi_rpu=strip=1", calls[0])
        self.assertEqual(Path(plain).name, "no-dolby-vision.mkv")


class Count(unittest.TestCase):
    def test_dolby_vision_trailing_field(self):
        for out, n in (("162072,\n", 162072), ("288\n", 288), ("", 0)):
            with patch.object(family.subprocess, "run", return_value=types.SimpleNamespace(stdout=out)):
                self.assertEqual(family._count("film.mkv"), n)


class RealRender(unittest.TestCase):
    """ffmpeg + mkvmerge on a 12 s synthetic film: only the keyframe span is re-encoded; everything else is identical."""
    def test_blur_is_inside_the_range_and_the_rest_is_bit_identical(self):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix="kizuna-family-"))
        src = d / "film.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:v", "libx264", "-g", "24", "-bf", "0",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(src)], check=True, capture_output=True)
        (d / "work").mkdir()
        (d / "work" / "cut-099.mkv").write_bytes(b"left by a crashed attempt")   # must not break the cut count
        out = family.render(src, [(5.0, 6.0)], d / "work")
        self.assertEqual(family._count(out), family._count(src))
        def inside(x, y):                                                        # x appears unchanged, in order, in y
            return bool(x) and any(y[i:i + len(x)] == x for i in range(len(y) - len(x) + 1))
        self.assertTrue(inside(family._md5(src, 0, 3), family._md5(out, 0, 3.5)))        # before the edit: untouched
        self.assertTrue(inside(family._md5(src, 8, 3), family._md5(out, 7.5, 4)))        # after it: untouched
        self.assertFalse(set(family._md5(src, 5.2, .5)) & set(family._md5(out, 5, 1)))  # inside: every frame blurred
        audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name",
                                "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout.strip()
        self.assertEqual(audio, "flac")                                            # silenced losslessly, see RealMute
        sheet = family.proof(out, [(5.0, 6.0)], d / "proof.jpg")
        self.assertGreater(os.path.getsize(sheet), 5000)

    def test_a_film_that_does_not_start_at_zero_is_blurred_on_the_exact_frames(self):
        # found 2026-12-25: with a 0.083 s start the re-encoded span held the wrong frames and the blur sat 2 frames off
        import tempfile
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "film.mkv")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
                            "-c:v", "libx264", "-g", "24", "-bf", "0", "-pix_fmt", "yuv420p", "-output_ts_offset", "0.25", src],
                           check=True, capture_output=True)
            self.assertAlmostEqual(family._start(src), 0.25, places=2)
            out = family.render(src, [(4.995, 5.995)], os.path.join(d, "work"))

            def pixels(v):
                raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(v), "-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt",
                                      "gray", "-f", "rawvideo", "-"], capture_output=True).stdout
                return np.frombuffer(raw, np.uint8).reshape(-1, 180, 320).astype(int)
            changed = np.where(np.abs(pixels(src) - pixels(out)).mean(axis=(1, 2)) > 5)[0]
        self.assertEqual(changed.tolist(), list(range(120, 144)))              # 5.0 s to 6.0 s at 24 fps, not one frame more


class RealMute(unittest.TestCase):
    def test_every_track_is_silent_exactly_while_blurred_and_unchanged_elsewhere(self):
        import tempfile
        import numpy as np
        with tempfile.TemporaryDirectory() as d:                                # starts at 0.25 s, like some real films
            src = os.path.join(d, "film.mkv")
            sound = "aevalsrc=0.4*sin(2*PI*(300+40*t)*t)|0.3*sin(2*PI*500*t):s=48000:d=12"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=12",
                            "-f", "lavfi", "-i", sound, "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "1:a", "-c:v", "libx264", "-g", "24",
                            "-bf", "0", "-pix_fmt", "yuv420p", "-c:a:0", "eac3", "-b:a:0", "192k", "-c:a:1", "aac", "-c:a:2", "flac",
                            "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ara", "-metadata:s:a:1", "title=تعليق",
                            "-disposition:a:0", "0", "-disposition:a:1", "default", "-output_ts_offset", "0.25", src], check=True, capture_output=True)
            out = family.render(src, [(3.0, 4.0), (8.0, 9.5)], os.path.join(d, "work"))

            def pcm(path, k):                                                   # by the file's own timestamps: film time + 0.25
                raw = subprocess.run(["ffmpeg", "-v", "error", "-copyts", "-i", str(path), "-map", f"0:a:{k}", "-af", "aresample=async=1:first_pts=0",
                                      "-ac", "1", "-f", "s16le", "-"], capture_output=True).stdout
                return np.frombuffer(raw, np.int16).astype(int)
            tags = family._probe(out, "-select_streams", "a", "-show_entries", "stream=codec_name:stream_tags=language,title:stream_disposition=default")
            self.assertEqual([(s["codec_name"], s["tags"].get("language"), s["tags"].get("title"), s["disposition"]["default"])
                              for s in tags["streams"]],
                             [("eac3", "eng", None, 0), ("flac", "ara", "تعليق", 1), ("flac", None, None, 0)])
            for k in range(3):
                x, y = pcm(src, k), pcm(out, k)
                self.assertLess(abs(len(x) - len(y)), 2000)
                for a, b in ((3.25, 4.25), (8.25, 9.75)):
                    self.assertLess(np.abs(y[int(a * 48000):int(b * 48000)]).max(), 20, (k, a))
                for a, b in ((0.4, 3.2), (4.3, 8.2), (9.8, 12.0)):          # same sound at the same moment outside
                    i, j = int(a * 48000), int(b * 48000)                       # within 1 ms: timestamps are rounded to it
                    self.assertLess(min(np.abs(x[i:j] - y[i + n:j + n]).max() for n in range(-48, 49)), 3, (k, a))


if __name__ == "__main__":
    unittest.main()
