"""Subtitle style (Settings > Arabic subtitles): validation, the ASS it writes, the fonts embedded with it (real
mkvmerge) and the libass preview (real ffmpeg)."""
import os
os.environ.setdefault("KIZUNA_SUBTITLE_LANGUAGE", "ar")   # this suite tests the Arabic pipeline
import base64
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import mux
import settings
import shows
import srt2ass
import subtitle_style as st
from test_reliability import make_video

HOUSE = "Style: Default,Cairo,82,&H00FFFFFF,&H000000FF,&H002F2C2B,&H9E000000,-1,0,0,0,95,100,0,0,1,2.6,1.2,2,180,180,42,1"
SRT = "1\n00:00:01,000 --> 00:00:03,000\nمرحبا\n\n2\n00:00:04,000 --> 00:00:06,000\nكيف حالك؟\n"


class Style(unittest.TestCase):
    def test_default_is_exactly_the_old_house_style(self):
        self.assertEqual(st.style_line(st.DEFAULT), HOUSE)

    def test_every_option_reaches_the_ass_style(self):
        line = st.style_line(dict(st.DEFAULT, font="Tajawal", size=70, bold=False, color="#FFEE00", position="top",
                                  margin=60, shadow=0, shadow_opacity=100, shadow_color="#112233"))
        self.assertEqual(line, "Style: Default,Tajawal,70,&H0000EEFF,&H000000FF,&H002F2C2B,&H00332211,0,0,0,0,95,100,0,0,"
                               "1,2.6,0,8,180,180,60,1")
        box = st.style_line(dict(st.DEFAULT, box=True, box_color="#102030", box_opacity=50, box_padding=12))
        self.assertIn(",&H80302010,", box)                                 # box colour, half transparent
        self.assertIn(",3,12,1.2,2,", box)                                  # opaque box, padding 12

    def test_bad_values_are_refused_with_a_reason(self):
        for bad, why in (({"font": "Comic Sans"}, "font"), ({"color": "red"}, "#RRGGBB"), ({"size": 500}, "between"),
                         ({"position": "middle"}, "bottom or top"), ({"outline": "thick"}, "numbers")):
            with self.assertRaisesRegex(ValueError, why):
                st.clean(bad)
        self.assertEqual(st.clean({"unknown": 1, "size": "90"})["size"], 90)

    def test_conversion_uses_the_given_or_saved_style(self):
        d = Path(tempfile.mkdtemp())
        try:
            (d / "a.srt").write_text(SRT, encoding="utf-8")
            srt2ass.convert(str(d / "a.srt"), str(d / "a.ass"), "T", style=dict(st.DEFAULT, font="Amiri"))
            text = (d / "a.ass").read_text(encoding="utf-8-sig")
            self.assertIn("Style: Default,Amiri,", text)
            self.assertEqual(text.count("\nDialogue:"), 2)
            self.assertEqual([Path(f).name for f in st.font_files(str(d / "a.ass"))], ["Amiri-Regular.ttf", "Amiri-Bold.ttf"])
            self.assertEqual([Path(f).name for f in st.font_files(str(d / "missing.ass"))], list(st.FONTS["Cairo"]))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_visual_order_punctuation_goes_back_to_the_end(self):
        # The Apothecary Diaries S03E08 (Crunchyroll Arabic, 2026-11-24): the closing comma and "..." were stored at
        # the start of the line, so under the RLM wrap they showed on the right
        # real pattern: commas, full stops and "..." moved to the start, the Arabic question mark (a right-to-left
        # letter) already at the end; <s> strikeout tags left by the conversion are removed
        visual = ["،هي أيضاً، في طريقها إلى العاصمة الغربيّة", "...وباء الجراد", "!انتظري", "ماذا قلت؟",
                  ".هذا صحيح", "هل هذا الرّجل بخير حقّاً؟", "<s>إي</s>", "مصدر أوبئة الجراد هو الغرب عادةً"]
        normal = ["هي أيضاً، في طريقها إلى العاصمة الغربيّة،", "وباء الجراد...", "انتظري!", "ماذا قلت؟",
                  "هذا صحيح.", "هل هذا الرّجل بخير حقّاً؟", "إي", "مصدر أوبئة الجراد هو الغرب عادةً"]
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            for name, texts in (("visual", visual * 2), ("normal", normal * 2)):     # a track, not 8 lines: the rule needs 5+
                (d / f"{name}.srt").write_text("".join(f"{i + 1}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{x}\n\n"
                                                       for i, x in enumerate(texts)), encoding="utf-8")
                srt2ass.convert(str(d / f"{name}.srt"), str(d / f"{name}.ass"), "T", lang="ar")
                got = [l.split(",", 9)[9].strip("‏") for l in (d / f"{name}.ass").read_text(encoding="utf-8-sig").splitlines()
                       if l.startswith("Dialogue")]
                self.assertEqual(got, normal * 2, name)             # both end up with the punctuation at the end

    def test_small_official_lines_keep_their_size_and_place(self):
        # The Apothecary Diaries S03E08: the "this story is fiction" note (Fiction_Disclaimer, size 10 next to the
        # dialogue's 26, bottom-left) came out in full dialogue size over the Japanese caption
        layout = ("[Script Info]\nPlayResX: 640\nPlayResY: 360\n\n[V4+ Styles]\n"
                  "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
                  "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
                  "MarginR, MarginV, Encoding\n"
                  "Style: Default,Adobe Arabic,26,&H00FFFFFF,&H000000FF,&H0,&H0,-1,0,0,0,100,100,0,0,1,1,0,2,10,10,20,0\n"
                  "Style: Fiction_Disclaimer,Adobe Arabic,10,&H00FFFFFF,&H000000FF,&H0,&H0,-1,0,0,0,100,100,0,0,1,1,0,1,143,18,49,0\n"
                  "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                  + "".join(f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i:02d}.90,Default,,0,0,0,,سطر {i}\n" for i in range(1, 9))
                  + "Dialogue: 0,0:01:30.99,0:01:33.99,Fiction_Disclaimer,Text,0000,0000,0000,,{\\fad(277,260)}هذه القصّة من نسج الخيال\n")
        srt = "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\nسطر {i}\n\n" for i in range(1, 9)) + \
            "9\n00:01:30,990 --> 00:01:33,990\nهذه القصّة من نسج الخيال\n"
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "o.ass").write_text(layout, encoding="utf-8")
            (d / "a.srt").write_text(srt, encoding="utf-8")
            srt2ass.convert(str(d / "a.srt"), str(d / "a.ass"), "T", style=dict(st.DEFAULT, size=78), lang="ar",
                            layout=str(d / "o.ass"))
            lines = [l.split(",", 9)[9] for l in (d / "a.ass").read_text(encoding="utf-8-sig").splitlines() if l.startswith("Dialogue")]
        self.assertTrue(lines[-1].startswith("{\\an1\\pos(429,933)\\fs30}"), lines[-1])     # 10/26 of 78, same place
        self.assertTrue(all(not l.startswith("{") for l in lines[:-1]))                    # dialogue: the user's style

    def test_dialogue_starting_with_a_sign_keeps_the_dialogue_style(self):
        layout = ("[Script Info]\nPlayResX: 640\nPlayResY: 360\n\n[V4+ Styles]\n"
                  "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
                  "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
                  "MarginR, MarginV, Encoding\n"
                  "Style: Default,Arial,26,&H00FFFFFF,&H000000FF,&H0,&H0,-1,0,0,0,100,100,0,0,1,1,0,2,10,10,20,0\n"
                  "Style: Sign,Arial,10,&H00FFFFFF,&H000000FF,&H0,&H0,-1,0,0,0,100,100,0,0,1,1,0,8,10,10,20,0\n"
                  "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                  "Dialogue: 0,0:00:05.00,0:00:07.00,Sign,,0,0,0,,لافتة\n"
                  "Dialogue: 0,0:00:05.00,0:00:07.00,Default,,0,0,0,,كلام مسموع\n")
        srt = "1\n00:00:05,000 --> 00:00:07,000\nكلام مسموع\n"
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "o.ass").write_text(layout, encoding="utf-8")
            (d / "a.srt").write_text(srt, encoding="utf-8")
            srt2ass.convert(str(d / "a.srt"), str(d / "a.ass"), "T", lang="ar", layout=str(d / "o.ass"))
            line = [l.split(",", 9)[9] for l in (d / "a.ass").read_text(encoding="utf-8-sig").splitlines() if l.startswith("Dialogue")][0]
        self.assertFalse(line.startswith("{"), line)                    # not shrunk and moved to the top

    def test_every_listed_font_file_is_shipped(self):
        for family, files in st.FONTS.items():
            for f in files:
                self.assertTrue(Path(st.FONT_DIR, f).stat().st_size > 10000, f)


class Saved(unittest.TestCase):
    def setUp(self):                                    # private settings file, like test_settings.Prefs
        self.d = Path(tempfile.mkdtemp())
        self.p = mock.patch.object(settings, "FILE", self.d / "settings.json")
        self.r = mock.patch.object(shows, "RESETS", self.d / "shows-pending.json")
        self.p.start()
        self.r.start()
        settings._cache.update(stamp="reset", data=dict(settings.DEFAULTS), damaged=False)

    def tearDown(self):
        self.p.stop()
        self.r.stop()
        settings._cache.update(stamp="reset", data=dict(settings.DEFAULTS), damaged=False)
        shutil.rmtree(self.d, ignore_errors=True)

    def test_style_saves_and_a_damaged_one_keeps_the_last_good(self):
        mine = dict(st.DEFAULT, font="Almarai", box=True)
        settings.update({"sub_style_ar": json.dumps(mine)})
        self.assertEqual(settings.get("sub_style_ar"), mine)
        self.assertEqual(st.current("ar"), mine)                            # what new subtitles are built with
        with self.assertRaises(settings.SettingsError):
            settings.update({"sub_style_ar": json.dumps({"font": "Nope"})})
        raw = json.loads(settings.FILE.read_text(encoding="utf-8"))
        raw["sub_style_ar"] = {"size": "huge"}
        settings.FILE.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(settings.get("sub_style_ar"), mine)


class RealTools(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_preview_is_drawn_by_libass_and_follows_the_style(self):
        a = st.preview(st.DEFAULT)
        b = st.preview(dict(st.DEFAULT, box=True, color="#FFEE00"))
        c = st.preview(st.DEFAULT, bright=True)
        for img in (a, b, c):
            self.assertTrue(base64.b64decode(img.split(",", 1)[1]).startswith(b"\x89PNG"))
        self.assertEqual(len({a, b, c}), 3)

    def test_mux_embeds_the_chosen_font(self):
        video = make_video(self.d / "Show - S01E01.mkv", seconds=8, rate=2)   # longer than the subtitles
        (self.d / "a.srt").write_text(SRT, encoding="utf-8")
        srt2ass.convert(str(self.d / "a.srt"), str(self.d / "a.ass"), "T", style=dict(st.DEFAULT, font="Tajawal"))
        mux.mux(video, str(self.d / "a.ass"))
        names = {a["file_name"] for a in mux.info(video).get("attachments", [])}
        self.assertEqual(names, {"Tajawal-Regular.ttf", "Tajawal-Bold.ttf"})

    def test_subtitle_is_lifted_off_letterbox_bars(self):
        import subprocess
        film = self.d / "Wide.mkv"                       # 2.39:1 picture with black bars inside 640x360, 10-bit like HDR
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x268:rate=10:duration=8",
                        "-vf", "pad=640:360:0:46:black", "-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=none",
                        str(film)], check=True, capture_output=True)
        top, bottom = mux.bars(str(film), 360, 8.0)
        self.assertAlmostEqual(top, 46 / 360, delta=0.02)
        self.assertAlmostEqual(bottom, 46 / 360, delta=0.02)
        (self.d / "a.srt").write_text(SRT, encoding="utf-8")
        ass = str(self.d / "a.ass")
        srt2ass.convert(str(self.d / "a.srt"), ass, "T", style=dict(st.DEFAULT, margin=42))
        self.assertTrue(mux.inside_picture(ass, top, bottom))
        style = [x for x in open(ass, encoding="utf-8-sig").read().splitlines() if x.startswith("Style:")][0].split(",")
        self.assertEqual(int(style[21]), 42 + round(bottom * 1080))          # bottom margin raised by the bar
        self.assertFalse(mux.inside_picture(ass, top, bottom))               # a second mux never raises it twice
        full = self.d / "Full.mkv"                                           # a 16:9 picture: nothing to lift
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=10:duration=8",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(full)], check=True, capture_output=True)
        self.assertEqual(mux.bars(str(full), 360, 8.0), (0.0, 0.0))

    def test_subdl_banner_is_dropped(self):
        srt = ("1\n00:00:01,100 --> 00:00:06,100\n• SubDL Subtitles v1.2.2 •\nBabyDriver(2017).WEB.AMAZON\n\n"
               "2\n00:00:51,940 --> 00:00:53,780\nمصرف\n")
        (self.d / "b.srt").write_text(srt, encoding="utf-8")
        self.assertEqual(srt2ass.convert(str(self.d / "b.srt"), str(self.d / "b.ass"), "T", lang="ar"), 1)


if __name__ == "__main__":
    unittest.main()
