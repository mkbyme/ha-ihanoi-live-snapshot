"""Exercise picture boundaries and actual HEVC-to-MP4 conversion without HA."""
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

MODULE_PATH = Path(__file__).parents[1] / "custom_components/ihanoi_live_snapshot/hevc.py"
SPEC = importlib.util.spec_from_file_location("ihanoi_hevc", MODULE_PATH)
hevc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hevc)


def packet(nal_type, first_slice=False):
    return bytes(12) + bytes((nal_type << 1, 1, 0x80 if first_slice else 0))


class VideoCollectorTests(unittest.TestCase):
    def test_waits_for_vps_and_counts_pictures_instead_of_slices(self):
        collector = hevc.VideoCollector(10, 1024)
        collector.feed(b"short", 0)
        collector.feed(packet(1, True), 0)
        self.assertFalse(collector.nals)
        for kind in (32, 33, 34):
            collector.feed(packet(kind), 0)
        collector.feed(packet(19, True), 1)
        collector.feed(packet(19), 1.1)
        collector.feed(packet(19), 1.2)
        self.assertEqual(collector.frame_count, 1)
        collector.feed(packet(1, True), 6)
        collector.feed(packet(1), 6.1)
        last_picture = list(collector.nals)
        collector.feed(packet(1, True), 11)
        self.assertTrue(collector.done)
        self.assertEqual(collector.nals, last_picture)
        self.assertAlmostEqual(collector.frame_rate, 0.2)
        collector.feed(packet(1), 12)
        self.assertEqual(collector.nals, last_picture)

    def test_buffer_limit_and_incomplete_video(self):
        collector = hevc.VideoCollector(10, 5)
        with self.assertRaisesRegex(RuntimeError, "buffer size"):
            collector.feed(packet(32), 0)
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            _ = collector.frame_rate

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_real_ten_second_mp4_is_decodable_h264(self):
        stream = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12",
                "-frames:v", "122", "-c:v", "libx265", "-threads", "1",
                "-x265-params", "pools=none:frame-threads=1:log-level=error:repeat-headers=1:keyint=24:bframes=0",
                "-f", "hevc", "pipe:1",
            ], capture_output=True, check=True, timeout=30,
        ).stdout
        collector = hevc.VideoCollector(10, 1024 * 1024)
        keyframe = hevc.KeyframeCollector()
        picture = -1
        for nal in re.split(b"\x00\x00(?:\x00)?\x01", stream):
            if len(nal) < 2:
                continue
            if (nal[0] >> 1) & 0x3F <= 31 and len(nal) >= 3 and nal[2] & 0x80:
                picture += 1
            message = bytes(12) + nal
            keyframe.feed(message)
            collector.feed(message, max(0, picture) / 12)
            if collector.done:
                break
        self.assertTrue(keyframe.done)
        self.assertEqual(collector.frame_count, 120)
        self.assertEqual(collector.frame_rate, 12)
        jpeg = hevc.decode_first_frame_to_image(hevc.build_annexb(keyframe.nals), quality=85)
        self.assertTrue(jpeg.startswith(b"\xff\xd8"))
        mp4 = hevc.encode_video_to_mp4(hevc.build_annexb(collector.nals), collector.frame_rate)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "clip.mp4"
            path.write_bytes(mp4)
            metadata = json.loads(subprocess.run(
                ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                capture_output=True, check=True, timeout=10,
            ).stdout)
            video = metadata["streams"][0]
            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual(video["pix_fmt"], "yuv420p")
            self.assertEqual(video["r_frame_rate"], "12/1")
            self.assertEqual((video["width"], video["height"]), (160, 90))
            self.assertAlmostEqual(float(metadata["format"]["duration"]), 10, delta=0.1)
            subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
                capture_output=True, check=True, timeout=10,
            )

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_resolution_limits_never_upscale_and_keep_aspect_ratio(self):
        stream = self.make_stream("320x240", "testsrc2", 12)
        for target, expected in [(None, (320, 240)), ((1920, 1080), (320, 240)), ((1280, 720), (320, 240)), ((256, 144), (192, 144))]:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                clip = Path(temporary) / "clip.mp4"
                clip.write_bytes(hevc.encode_video_to_mp4(stream, 12, target))
                metadata = json.loads(subprocess.run(
                    ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(clip)],
                    capture_output=True, check=True, timeout=10,
                ).stdout)["streams"][0]
                self.assertEqual((metadata["width"], metadata["height"]), expected)
                self.assertEqual(metadata["r_frame_rate"], "12/1")

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_video_timestamp_is_rendered_and_clock_advances(self):
        stream = self.make_stream("640x360", "color=c=black", 24)
        timestamp = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone(timedelta(hours=7)))
        with tempfile.TemporaryDirectory() as temporary:
            clip = Path(temporary) / "timestamp.mp4"
            with self.assertNoLogs(hevc._LOGGER, level="WARNING"):
                clip.write_bytes(hevc.encode_video_to_mp4(stream, 12, timestamp=timestamp))
            frames = []
            for position in ("0", "1"):
                pixels = subprocess.run(
                    ["ffmpeg", "-v", "error", "-ss", position, "-i", str(clip),
                     "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"],
                    capture_output=True, check=True, timeout=10,
                ).stdout
                self.assertGreater(sum(value > 128 for value in pixels), 100)
                frames.append(pixels)
            self.assertGreater(sum(abs(a-b) > 32 for a, b in zip(*frames)), 10)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_sixty_second_video_has_900_frames_at_15fps(self):
        # Simulate a source delivering 120 pictures over 60 seconds; resampling
        # should preserve the minute of real time while producing 900 output frames.
        stream = self.make_stream("160x90", "testsrc2", 120, rate=2)
        with tempfile.TemporaryDirectory() as temporary:
            clip = Path(temporary) / "minute.mp4"
            clip.write_bytes(hevc.encode_video_to_mp4(stream, 2, output_frame_rate=15, duration=60))
            metadata = json.loads(subprocess.run(
                ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format",
                 "-of", "json", str(clip)],
                capture_output=True, check=True, timeout=10,
            ).stdout)
            self.assertEqual(metadata["streams"][0]["nb_read_frames"], "900")
            self.assertEqual(metadata["streams"][0]["r_frame_rate"], "15/1")
            self.assertAlmostEqual(float(metadata["format"]["duration"]), 60, delta=0.001)

    def test_native_picture_budget_is_independent_of_bursty_or_delayed_delivery(self):
        for elapsed in (0, 0.05, 2.0):
            with self.subTest(elapsed=elapsed):
                collector = hevc.VideoCollector(1, 1024 * 1024)
                collector.source_frame_rate = 25
                for kind in (32, 33, 34):
                    collector.feed(packet(kind), 0)
                for index in range(25):
                    collector.feed(packet(19 if index == 0 else 1, True), index * elapsed / 25)
                self.assertFalse(collector.done)
                collector.feed(packet(1, True), elapsed)
                self.assertTrue(collector.done)
                self.assertEqual(collector.frame_count, 25)
                self.assertEqual(collector.frame_rate, 25)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_detects_native_and_fractional_rates_instead_of_demuxer_default(self):
        for rate in (12, 25, "30000/1001"):
            with self.subTest(rate=rate):
                stream = self.make_stream("160x90", "testsrc2", 3, rate=rate)
                expected = 30000 / 1001 if isinstance(rate, str) else rate
                self.assertAlmostEqual(hevc.detect_frame_rate(stream), expected)
        self.assertIsNone(hevc.detect_frame_rate(b"invalid HEVC"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_native_cadence_keeps_every_reordered_picture_and_faststart_index(self):
        # Each successive source picture is brighter. B pictures exercise decoder
        # reordering; a deliberately wrong arrival-derived rate must not retime it.
        stream = self.make_stream("160x90", "nullsrc", 50, rate=25, bframes=3,
                                  filters="geq=lum='16+N*4':cb=128:cr=128")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "native.mp4"
            video = hevc.encode_video_to_mp4(stream, 19.37, duration=2)
            path.write_bytes(video)
            metadata = self.probe_frames(path)
            self.assertEqual(metadata["streams"][0]["r_frame_rate"], "25/1")
            self.assertEqual(metadata["streams"][0]["nb_read_frames"], "50")
            self.assertAlmostEqual(float(metadata["format"]["duration"]), 2, delta=0.001)
            points = [float(frame["best_effort_timestamp_time"]) for frame in metadata["frames"]]
            for index, point in enumerate(points):
                self.assertAlmostEqual(point, index / 25, delta=0.00001)
            # A regular indexed MP4 advertises metadata before video bytes.
            self.assertLess(video.index(b"moov"), video.index(b"mdat"))
            pixels = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=2:2",
                 "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"],
                capture_output=True, check=True, timeout=10,
            ).stdout
            self.assertEqual(len(pixels), 50 * 6)
            for index in range(50):
                self.assertAlmostEqual(pixels[index * 6], 16 + index * 4, delta=3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_all_output_rates_have_even_pts_and_keep_playback_duration(self):
        stream = self.make_stream("160x90", "testsrc2", 50, rate=25)
        for rate in (24, 15, 10, 5):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "clip.mp4"
                path.write_bytes(hevc.encode_video_to_mp4(stream, 19.37, output_frame_rate=rate, duration=2))
                metadata = self.probe_frames(path)
                self.assertEqual(metadata["streams"][0]["r_frame_rate"], f"{rate}/1")
                self.assertEqual(metadata["streams"][0]["nb_read_frames"], str(rate * 2))
                self.assertAlmostEqual(float(metadata["format"]["duration"]), 2, delta=0.001)
                for index, frame in enumerate(metadata["frames"]):
                    self.assertAlmostEqual(float(frame["best_effort_timestamp_time"]), index / rate, delta=0.00001)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_full_hd_cap_downscales_a_larger_source(self):
        stream = self.make_stream("2560x1440", "color=c=black", 2, rate=2)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "full-hd.mp4"
            path.write_bytes(hevc.encode_video_to_mp4(stream, 2, size=(1920, 1080)))
            metadata = self.probe_frames(path)["streams"][0]
            self.assertEqual((metadata["width"], metadata["height"]), (1920, 1080))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_missing_reference_picture_is_rejected_instead_of_saving_a_short_clip(self):
        stream = self.make_stream("160x90", "testsrc2", 24)
        nals = [nal for nal in re.split(b"\x00\x00(?:\x00)?\x01", stream) if len(nal) >= 3]
        missing = next(index for index, nal in enumerate(nals) if nal[0] >> 1 & 0x3f == 1)
        del nals[missing]
        with self.assertRaisesRegex(RuntimeError, "ffmpeg failed"):
            hevc.encode_video_to_mp4(hevc.build_annexb(nals), 12)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
    def test_fractional_source_rate_is_preserved_without_rounding_to_an_integer(self):
        stream = self.make_stream("160x90", "testsrc2", 30, rate="30000/1001")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fractional.mp4"
            path.write_bytes(hevc.encode_video_to_mp4(stream, 27.6))
            metadata = self.probe_frames(path)
            self.assertEqual(metadata["streams"][0]["r_frame_rate"], "30000/1001")
            self.assertEqual(metadata["streams"][0]["nb_read_frames"], "30")
            self.assertAlmostEqual(float(metadata["format"]["duration"]), 1.001, delta=0.001)

    @staticmethod
    def probe_frames(path):
        return json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format", "-show_frames",
             "-of", "json", str(path)], capture_output=True, check=True, timeout=10,
        ).stdout)

    @staticmethod
    def make_stream(size, source, frames, rate=12, bframes=0, filters=None):
        input_args = ["-f", "lavfi", "-i", f"{source}{':' if '=' in source else '='}size={size}:rate={rate}"]
        if filters:
            input_args += ["-vf", filters]
        return subprocess.run(
            ["ffmpeg", "-v", "error", *input_args,
             "-frames:v", str(frames), "-c:v", "libx265", "-threads", "1",
             "-x265-params", f"pools=none:frame-threads=1:log-level=error:bframes={bframes}",
             "-f", "hevc", "pipe:1"],
            capture_output=True, check=True, timeout=30,
        ).stdout


if __name__ == "__main__":
    unittest.main()
