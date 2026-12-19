"""Core tests: probing, presets, encoding and verification."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resolve_ready.core.encoder import encode
from resolve_ready.core.presets import (  # noqa: E402
    DEFAULT_PRESET_ID,
    PRESETS,
    build_command,
    estimate_size_mb,
    get_preset,
)
from resolve_ready.core.probe import (  # noqa: E402
    MediaInfo,
    ProbeError,
    _parse_rotation,
    check_compatibility,
    find_media,
    probe,
)
from resolve_ready.core.settings import (  # noqa: E402
    DEFAULTS,
    SETTINGS_VERSION,
    Settings,
)
from resolve_ready.core.verify import verify_output  # noqa: E402


def make_sample(path: Path, *, audio: bool = True, seconds: int = 1,
                size: str = "320x240") -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc2=duration={seconds}:size={size}:rate=25",
    ]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-b:a", "96k", "-shortest"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True, capture_output=True)


def make_rotated_sample(path: Path, *, degrees: int = 90) -> None:
    """Create a sample with display rotation metadata attached."""
    base = path.with_name(path.stem + "-base.mp4")
    make_sample(base, seconds=1, size="640x360")
    attempts = [
        ["-display_rotation", str(degrees), "-i", str(base)],
        ["-i", str(base), "-metadata:s:v:0", f"rotate={degrees}"],
    ]
    for args in attempts:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args,
               "-c", "copy", str(path)]
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode == 0 and path.exists():
            return
    raise RuntimeError("could not create a rotated sample with ffmpeg")


class SettingsTests(unittest.TestCase):
    def test_conversion_defaults(self) -> None:
        self.assertEqual(DEFAULTS["preset"], "dnxhr_hq")
        self.assertEqual(DEFAULTS["output_mode"], "subfolder")
        self.assertFalse(DEFAULTS["make_backup"])
        self.assertTrue(DEFAULTS["skip_compatible"])

    def test_legacy_settings_reset_conversion_defaults_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "preset": "prores_proxy",
                        "output_mode": "same",
                        "custom_dir": "/tmp/out",
                        "make_backup": True,
                        "skip_compatible": False,
                        "theme": "light",
                        "window_width": 1200,
                        "window_height": 800,
                    }
                ),
                encoding="utf-8",
            )

            settings = Settings(path)

            self.assertEqual(settings.get("preset"), "dnxhr_hq")
            self.assertEqual(settings.get("output_mode"), "subfolder")
            self.assertEqual(settings.get("custom_dir"), "")
            self.assertFalse(settings.get("make_backup"))
            self.assertTrue(settings.get("skip_compatible"))
            self.assertEqual(settings.get("theme"), "light")
            self.assertEqual(settings.get("window_width"), 1200)
            self.assertEqual(settings.get("window_height"), 800)

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["settings_version"], SETTINGS_VERSION)
            self.assertEqual(saved["preset"], "dnxhr_hq")

    def test_current_settings_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "settings_version": SETTINGS_VERSION,
                        "preset": "prores_proxy",
                        "output_mode": "same",
                        "make_backup": True,
                        "skip_compatible": False,
                    }
                ),
                encoding="utf-8",
            )

            settings = Settings(path)

            self.assertEqual(settings.get("preset"), "prores_proxy")
            self.assertEqual(settings.get("output_mode"), "same")
            self.assertTrue(settings.get("make_backup"))
            self.assertFalse(settings.get("skip_compatible"))


class ProbeTests(unittest.TestCase):
    def test_probe_and_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.mp4"
            make_sample(sample)
            info = probe(sample)

            self.assertEqual((info.width, info.height), (320, 240))
            self.assertEqual(float(info.fps), 25.0)
            self.assertEqual(info.vcodec, "h264")
            self.assertEqual(info.acodec, "aac")
            self.assertTrue(info.has_audio)

            compat = check_compatibility(info)
            self.assertFalse(compat.ready)
            self.assertTrue(any("H264" in r or "H.264" in r for r in compat.reasons))
            self.assertTrue(any("AAC" in r for r in compat.reasons))

    def test_resolve_ready_media_is_compatible(self) -> None:
        info = MediaInfo(
            path=Path("ready.mov"), duration=10.0, width=1920, height=1080,
            fps=Fraction(25, 1), vcodec="dnxhd", vprofile="DNXHR SQ", pix_fmt="yuv422p",
            acodec="pcm_s24le", sample_rate=48000, channels=2,
            container="mov", size=1000, bit_rate=50_000_000,
        )
        self.assertTrue(check_compatibility(info).ready)

    def test_pcm_at_44100_needs_attention(self) -> None:
        info = MediaInfo(
            path=Path("odd.mov"), duration=10.0, width=1280, height=720,
            fps=Fraction(25, 1), vcodec="prores", vprofile="HQ", pix_fmt="yuv422p10le",
            acodec="pcm_s24le", sample_rate=44100, channels=2,
            container="mov", size=1000, bit_rate=50_000_000,
        )
        self.assertFalse(check_compatibility(info).ready)

    def test_find_media_is_recursive_and_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            sample = root / "sub" / "clip.mp4"
            make_sample(sample, audio=False)
            found = find_media([str(root), str(sample), str(root / "missing.mp4")])
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].resolve(), sample.resolve())

    def test_corrupt_file_raises_probe_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            corrupt = Path(tmp) / "corrupt.mp4"
            corrupt.write_bytes(b"not a video file")
            with self.assertRaises(ProbeError):
                probe(corrupt)

    def test_rotation_is_normalized(self) -> None:
        def side(rotation: int) -> dict:
            return {"side_data_list": [{"rotation": rotation}]}

        self.assertEqual(_parse_rotation(side(90)), 90)
        self.assertEqual(_parse_rotation(side(-90)), 270)
        self.assertEqual(_parse_rotation(side(270)), 270)
        self.assertEqual(_parse_rotation(side(-270)), 90)
        self.assertEqual(_parse_rotation(side(180)), 180)
        self.assertEqual(_parse_rotation(side(0)), 0)
        self.assertEqual(_parse_rotation({"tags": {"rotate": "90"}}), 90)
        self.assertEqual(_parse_rotation({}), 0)
        self.assertEqual(_parse_rotation({"tags": {"rotate": "bad"}}), 0)

    def test_unreliable_vfr_rate_uses_packet_average(self) -> None:
        data = {
            "streams": [{
                "index": 0,
                "codec_type": "video",
                "codec_name": "vp8",
                "width": 1920,
                "height": 1080,
                "pix_fmt": "yuv420p",
                "avg_frame_rate": "1000/33",
                "r_frame_rate": "1000/1",
            }],
            "format": {
                "duration": "143.171750",
                "format_name": "matroska,webm",
                "size": "20547807",
                "bit_rate": "1148000",
            },
        }
        proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(data), stderr="")
        with patch("resolve_ready.core.probe.subprocess.run", return_value=proc), \
                patch("resolve_ready.core.probe._count_video_packets",
                      return_value=1571) as count_packets:
            info = probe("screencast.webm")

        self.assertAlmostEqual(float(info.fps), 1571 / 143.17175, places=4)
        count_packets.assert_called_once()


class VerifyTests(unittest.TestCase):
    def test_verify_tolerates_vfr_average_fps_jitter(self) -> None:
        src = MediaInfo(
            path=Path("source.webm"), duration=143.187, width=1280, height=720,
            fps=Fraction(1000, 91), vcodec="vp9", vprofile="", pix_fmt="yuv420p",
            acodec="opus", sample_rate=48000, channels=2,
            container="matroska,webm", size=1000, bit_rate=1,
        )
        out = replace(
            src,
            path=Path("output.mov"),
            fps=Fraction(1571000, 143187),
            vcodec="dnxhd",
            vprofile="DNXHR SQ",
            pix_fmt="yuv422p",
            acodec="pcm_s24le",
            container="mov",
        )
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "output.mov"
            dst.write_bytes(b"\0" * 2048)

            with patch("resolve_ready.core.verify.probe", return_value=out):
                ok, message = verify_output(src, dst, get_preset("dnxhr_sq"))
            self.assertTrue(ok, message)

            bad = replace(out, fps=Fraction(30, 1))
            with patch("resolve_ready.core.verify.probe", return_value=bad):
                ok, _ = verify_output(src, dst, get_preset("dnxhr_sq"))
            self.assertFalse(ok)


class PresetTests(unittest.TestCase):
    def test_default_preset(self) -> None:
        self.assertEqual(get_preset("dnxhr_sq").profile, "dnxhr_sq")
        self.assertEqual(get_preset("nope").id, DEFAULT_PRESET_ID)

    def test_estimate_size(self) -> None:
        preset = get_preset("dnxhr_sq")
        size = estimate_size_mb(60.0, preset, True)
        self.assertGreater(size, 400)
        self.assertLess(size, 500)

    def test_command_structure(self) -> None:
        info = MediaInfo(
            path=Path("in.mp4"), duration=5.0, width=1280, height=720,
            fps=Fraction(25, 1), vcodec="h264", vprofile="High", pix_fmt="yuv420p",
            acodec="aac", sample_rate=44100, channels=2,
            container="mp4", size=1, bit_rate=1,
        )
        cmd = build_command(Path("in.mp4"), Path("out.mov"), info, get_preset("dnxhr_sq"))
        self.assertIn("-progress", cmd)
        self.assertIn("dnxhr_sq", cmd)
        self.assertIn("pcm_s24le", cmd)
        self.assertIn("48000", cmd)
        self.assertEqual(cmd[-1], "out.mov")


class EncodeTests(unittest.TestCase):
    def test_encode_verify_dnxhr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            make_sample(src)
            info = probe(src)
            out = Path(tmp) / "out.mov"
            seen: list[float] = []

            result = encode(info, get_preset("dnxhr_sq"), out, on_progress=seen.append)
            self.assertTrue(result.ok, result.error)
            self.assertTrue(out.exists())
            if seen:
                self.assertLessEqual(max(seen), 1.0)

            ok, message = verify_output(info, out, get_preset("dnxhr_sq"))
            self.assertTrue(ok, message)

            # A ProRes preset must not validate a DNxHR file.
            ok, _ = verify_output(info, out, get_preset("prores_422"))
            self.assertFalse(ok)

    def test_encode_silent_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "silent.mp4"
            make_sample(src, audio=False)
            info = probe(src)
            self.assertFalse(info.has_audio)
            out = Path(tmp) / "silent.mov"
            result = encode(info, get_preset("dnxhr_lb"), out)
            self.assertTrue(result.ok, result.error)
            ok, message = verify_output(info, out, get_preset("dnxhr_lb"))
            self.assertTrue(ok, message)

    def test_encode_prores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            make_sample(src)
            info = probe(src)
            out = Path(tmp) / "out.mov"
            result = encode(info, get_preset("prores_422"), out)
            self.assertTrue(result.ok, result.error)
            ok, message = verify_output(info, out, get_preset("prores_422"))
            self.assertTrue(ok, message)

    def test_all_presets_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            make_sample(src)
            info = probe(src)
            for preset in PRESETS:
                with self.subTest(preset=preset.id):
                    out = Path(tmp) / f"{preset.id}.mov"
                    result = encode(info, preset, out)
                    self.assertTrue(result.ok, result.error)
                    ok, message = verify_output(info, out, preset)
                    self.assertTrue(ok, message)

    def test_encode_rotated_video_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "rotated.mp4"
            try:
                make_rotated_sample(src)
            except RuntimeError as exc:
                self.skipTest(str(exc))
            info = probe(src)
            if info.rotation not in (90, 270):
                self.skipTest("ffmpeg fixture has no readable rotation metadata")

            out = Path(tmp) / "rotated.mov"
            preset = get_preset("dnxhr_sq")
            result = encode(info, preset, out)
            self.assertTrue(result.ok, result.error)
            ok, message = verify_output(info, out, preset)
            self.assertTrue(ok, message)

            encoded = probe(out)
            self.assertEqual((encoded.width, encoded.height),
                             (info.height, info.width))

    def test_cancel_removes_temporary_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src.mp4"
            make_sample(src, seconds=2)
            info = probe(src)
            out = Path(tmp) / "cancelled.mov"
            cancel_event = threading.Event()
            cancel_event.set()

            result = encode(info, get_preset("dnxhr_hq"), out,
                            cancel_event=cancel_event)

            self.assertFalse(result.ok)
            self.assertTrue(result.cancelled)
            self.assertFalse(out.exists())

    def test_ffmpeg_failure_removes_temporary_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            info = MediaInfo(
                path=Path(tmp) / "missing.mp4", duration=1.0,
                width=320, height=240, fps=Fraction(25, 1),
                vcodec="h264", vprofile="High", pix_fmt="yuv420p",
                acodec=None, sample_rate=None, channels=None,
                container="mp4", size=0, bit_rate=0,
            )
            out = Path(tmp) / "failed.mov"
            result = encode(info, get_preset("dnxhr_hq"), out)

            self.assertFalse(result.ok)
            self.assertFalse(result.cancelled)
            self.assertIn("exited with code", result.error)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
