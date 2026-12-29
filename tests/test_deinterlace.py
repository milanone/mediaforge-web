"""Deinterlace: same filter in the desktop and web apps, and a real run on a synthetic interlaced clip."""
import importlib.util
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("webapp", ROOT / "app.py")
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)
spec = importlib.util.spec_from_file_location("mediaforge", ROOT.parent / "MediaForge" / "MediaForge.pyw")
desk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desk)

VIDEO = {"codec_type": "video", "codec_name": "mpeg2video", "pix_fmt": "yuv420p", "width": 720, "height": 576,
         "r_frame_rate": "25/1"}


class Filters(unittest.TestCase):
    def test_same_filter_first_in_both_apps(self):
        for web_value, desk_value, mode in (("frame", "Same frame rate", "send_frame"),
                                            ("field", "Double frame rate", "send_field")):
            expected = f"bwdif=mode={mode}:parity=auto:deint=all"
            w = web.build_filters({"deinterlace": web_value, "resolution_cap": 480}, VIDEO)
            d = desk.costruisci_filtri_video({"deinterlace": desk_value, "limite_res": 480}, VIDEO, scala_gpu=True)
            self.assertEqual((w[0], d[0]), (expected, expected))
            self.assertTrue(w[1].startswith("scale=") and d[1].startswith("scale="), (w, d))

    def test_off_and_copy(self):
        self.assertEqual(web.build_filters({}, VIDEO), [])
        self.assertIsNone(desk.deinterlace_mode({"deinterlace": "Double frame rate", "vcodec": "copy"}))
        self.assertIsNone(web.deinterlace_mode({"deinterlace": "field", "codec": web.COPY_VIDEO}))

    def test_film_speed_counts_the_fields(self):
        self.assertEqual(web.film_speed_rate({"deinterlace": "field"}, VIDEO, 24 / 25), "48/1")
        self.assertEqual(desk.film_speed_rate({"deinterlace": "Double frame rate"}, VIDEO, 24 / 25), "48/1")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not found")
class Encode(unittest.TestCase):
    def test_desktop_command_gives_progressive_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "i.mpg"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=720x576:rate=50", "-t", "2",
                            "-vf", "tinterlace=interleave_bottom,fieldorder=bff", "-c:v", "mpeg2video",
                            "-flags", "+ilme+ildct", str(src)], check=True, stdin=subprocess.DEVNULL)
            data = desk.ffprobe_json(src)
            for choice, rate, frames in (("Same frame rate", "25/1", 50), ("Double frame rate", "50/1", 100)):
                out = Path(tmp) / f"{frames}.mp4"
                opts = {"vcodec": "libx265", "quality": 28, "look_ahead": False, "audio": "copy", "subs": "no",
                        "deinterlace": choice}
                cmd = desk.build_ffmpeg_cmd(src, out, opts, data)
                res = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL)
                self.assertEqual(res.returncode, 0, res.stderr[-600:])
                probe = json.loads(subprocess.run(
                    ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                     "stream=r_frame_rate,nb_read_frames,field_order", "-of", "json", str(out)],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout)["streams"][0]
                self.assertEqual(probe["r_frame_rate"], rate)
                self.assertAlmostEqual(int(probe["nb_read_frames"]), frames, delta=2)
                self.assertIn(probe.get("field_order", "progressive"), ("progressive", "unknown"))


if __name__ == "__main__":
    unittest.main()
