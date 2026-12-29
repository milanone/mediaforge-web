"""Film speed change: same rules as the desktop app, and the web command run with real ffmpeg."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_parity import DESKTOP, load_desktop, web

OPTS = {"codec": "libx265", "quality": 28, "look_ahead": False, "audio_mode": "copy", "subs_mode": "copy",
        "speed": "25 → 23.976", "keep_pitch": True}


class FilmSpeed(unittest.TestCase):
    @unittest.skipUnless(DESKTOP.exists(), "desktop MediaForge.pyw not found next to this repo")
    def test_same_rules_as_desktop(self):
        desk = load_desktop()
        self.assertEqual(web.SPEED_CHOICES, desk.SPEED_CHOICES)
        self.assertEqual(web.SPEED_STARTS, desk.SPEED_STARTS)
        self.assertEqual(web.SPEED_ENCODERS, desk.SPEED_ENCODERS)
        for stream in ({"codec_name": "ac3", "channels": 6, "bit_rate": "640000"}, {"codec_name": "dts", "channels": 6},
                       {"codec_name": "aac", "channels": 2}, {"codec_name": "pcm_s24le"}, {"codec_name": "flac"}):
            self.assertEqual(web.speed_audio_codec(stream), desk.speed_audio_codec(stream))
        for name in web.SPEED_CHOICES:
            video = {"r_frame_rate": "25/1"}
            speed = web.SPEED_CHOICES[name]
            self.assertEqual(web.film_speed_rate({}, video, speed), desk.film_speed_rate({}, video, speed))
            self.assertEqual(web.film_speed_warning(dict(OPTS, speed=name), video),
                             desk.film_speed_warning({"speed": name}, video))

    def test_does_not_apply_to_copy_or_audio_only(self):
        self.assertEqual(web.film_speed(dict(OPTS, codec=web.COPY_VIDEO)), 1.0)
        self.assertEqual(web.film_speed(dict(OPTS, audio_only=True)), 1.0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not available")
    def test_real_film(self):
        speed = web.film_speed(OPTS)

        def run(cmd):
            r = subprocess.run(list(map(str, cmd)), capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr)
            return r

        def cues(path):
            out = run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:s", "-f", "srt", "-"]).stdout
            return [line.split(" --> ")[0] for line in out.splitlines() if "-->" in line]

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "s.srt").write_text("1\n00:00:05,000 --> 00:00:06,000\nA\n", encoding="utf-8")
            (tmp / "c.txt").write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=5000\n"
                                       "[CHAPTER]\nTIMEBASE=1/1000\nSTART=5000\nEND=12000\n", encoding="utf-8")
            src = tmp / "src.mkv"
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=12", "-f", "lavfi",
                 "-i", "sine=d=12:r=48000", "-i", tmp / "s.srt", "-i", tmp / "c.txt", "-map", "0", "-map", "1",
                 "-map", "2", "-map_chapters", "3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3",
                 "-c:s", "srt", src])
            probe = web.ffprobe_json(src)
            opts = dict(OPTS, speed_chapters=web.film_speed_chapters(probe, OPTS, tmp / "ch.txt"))

            def encode(dst, **extra):
                cmd = web.build_cmd(src, dst, dict(opts, **extra), probe, hw=False)
                run([web.FFMPEG, *cmd[1:]])
                return web.ffprobe_json(dst)

            for name in ("out.mkv", "out.mp4"):
                out = encode(tmp / name)
                self.assertEqual(out["streams"][0]["r_frame_rate"], "24000/1001")
                self.assertAlmostEqual(float(out["format"]["duration"]), 12 / speed, delta=0.06)
                self.assertEqual(out["streams"][1]["codec_name"], "ac3")
                self.assertEqual(cues(tmp / name), ["00:00:05,213"])
                self.assertAlmostEqual(float(out["chapters"][1]["start_time"]), 5 / speed, delta=0.002)

            encode(tmp / "nosubs.mkv", subs_mode="no")
            run(web.build_postmux_subs_cmd(tmp / "nosubs.mkv", src, probe, dict(opts, subs_mode="mux"),
                                           tmp / "post.mkv"))
            self.assertEqual(cues(tmp / "post.mkv"), ["00:00:05,213"])
            self.assertAlmostEqual(float(web.ffprobe_json(tmp / "post.mkv")["chapters"][1]["start_time"]), 5 / speed,
                                   delta=0.002)


if __name__ == "__main__":
    unittest.main()
