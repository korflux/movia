"""Contratos temporais e transporte da revisao sem depender da interface."""
import io
import json
import math
import os
import re
from dataclasses import replace
from fractions import Fraction
import subprocess
import threading
import shutil
from pathlib import Path
import unittest
from unittest.mock import patch

from editor import dependencies, media
from editor.render import live
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from editor.render.windows import TimeWindow, remaining_reads
from editor.plan.validation import load_validated_plan
from tests.test_finish_review import window_digests
from tests.test_live_stream import (TEXT_LAYER, LiveStreamTestCase, full_outputs, live_outputs, live_workdir, load,
                                    parse_framemd5)
from tests.test_decode_windows import plan, segment


class ReviewTimeTests(unittest.TestCase):
    """Exige janelas limitadas e taxa racional sem arredondamento previo."""

    def test_bounded_window_at_zero_is_active_and_excludes_future_items(self):
        window = TimeWindow(0.0, 5.0)
        self.assertTrue(window.active)
        self.assertEqual(window.skip(0, 1), 0)
        self.assertIsNone(window.skip(5, 6))
        self.assertIsNone(window.skip(6, 8))

    def test_validated_review_paths_apply_only_to_fractional_resolution(self):
        """A revisão pode usar o proxy próprio; full e validação mantêm o original."""
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copy2(fixture / "plan.json", root / "plan.json")
            document, validation = load_validated_plan(root)
            source_id = document["segments"][0]["video"]["source_id"]
            record = next(item for item in validation["sources"] if item["id"] == source_id)
            original = record["path"]
            selected = root / "review-proxy.mp4"
            shutil.copy2(original, selected)
            fractional = live.prepare_review_video(root, document, validation, 0, 5, "1/2",
                                                   read_paths={source_id: selected})
            full = live.prepare_review_video(root, document, validation, 0, 5, "full",
                                             read_paths={source_id: selected})
            self.assertEqual(next(item for item in fractional.source_records if item["id"] == source_id)["path"], str(selected))
            self.assertEqual(next(item for item in full.source_records if item["id"] == source_id)["path"], original)
            self.assertEqual(record["path"], original)

    def test_reads_stop_at_window_end_and_skip_later_sources(self):
        doc = {"segments": [
            {"video": {"source_id": "a", "in_s": 1, "out_s": 11}, "audio": {"tracks": []}},
            {"video": {"source_id": "b", "in_s": 0, "out_s": 5}, "audio": {"tracks": []}},
        ], "layers": []}
        timeline = [{"start_s": 0, "end_s": 10, "audio_start_s": 0, "audio_end_s": 10},
                    {"start_s": 10, "end_s": 15, "audio_start_s": 10, "audio_end_s": 15}]
        self.assertEqual(list(remaining_reads(doc, timeline, TimeWindow(0, 5))), [("a", 1, 6)])

    def test_bounded_av_graph_stops_at_end_even_when_start_is_zero(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            document = json.loads((fixture / "plan.json").read_text(encoding="utf-8"))
            document["audio_processing"]["normalize_loudness"] = False
            document["audio_processing"]["limiter"]["enabled"] = False
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            full = live.prepare_live(root, doc, validation, 0, "1/3")
            graph = build_ffmpeg_graph(doc, validation, canvas_width=full.width, canvas_height=full.height,
                                       windows=True, time_window=TimeWindow(0, 0.25))
            state = replace(full, graph=graph)
            frames_path = root / "bounded.md5"
            with live.filter_script(root, state) as script:
                outputs = ["-map", f"[{graph.video_label}]", "-r", str(state.frame_rate), "-f", "framemd5", str(frames_path),
                           "-map", f"[{graph.audio_label}]", "-ac", "2", "-ar", "48000", "-f", "f32le", "pipe:1"]
                pcm = subprocess.run([exe, *live.live_arguments(state, script, outputs)],
                                     capture_output=True, check=True, timeout=30).stdout
            self.assertEqual(len(parse_framemd5(frames_path.read_text())), math.ceil(0.25 * state.frame_rate))
            self.assertEqual(len(pcm), 12000 * 2 * 4)

    def test_bounded_graph_with_only_future_audio_has_no_audio_stream(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            document = json.loads((fixture / "plan.json").read_text(encoding="utf-8"))
            document["segments"][0]["audio"] = {"mode":"mute", "tracks":[]}
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            graph = build_ffmpeg_graph(doc, validation, canvas_width=160, canvas_height=90,
                                       windows=True, time_window=TimeWindow(0, 0.25))
            self.assertFalse(graph.has_audio)
            self.assertIsNone(graph.audio_label)

    def test_frame_rate_keeps_exact_ratio_and_rejects_bad_data(self):
        self.assertEqual(media._parse_frame_rate_ratio('30000/1001'), Fraction(30000, 1001))
        for value in (None, '0/0', '1/0', '-1/1', 'nan/1', '1.5/1'):
            with self.subTest(value=value):
                self.assertIsNone(media._parse_frame_rate_ratio(value))

    def test_review_uses_25_only_for_really_missing_frame_rate(self):
        doc = {"segments": [{"video": {"source_id": "v"}}]}
        validation = {"sources": [{"id": "v", "video_frame_rate": None}],
                      "_video_frame_rates": {"v": (None, False)}}
        self.assertEqual(live.review_frame_rate(doc, validation), Fraction(25))
        validation["_video_frame_rates"]["v"] = (None, True)
        with self.assertRaises(live.CliError):
            live.review_frame_rate(doc, validation)
        validation["_video_frame_rates"]["v"] = (None, False)
        validation["sources"][0]["video_frame_rate"] = 29.97
        with self.assertRaises(live.CliError):
            live.review_frame_rate(doc, validation)

    def test_audio_and_video_keep_one_frame_origin_across_float_boundaries(self):
        """O tempo retornado pelo vídeo e sua vizinhança usam o mesmo índice para o áudio."""
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            source = root / "sources" / "main.mp4"
            subprocess.run(
                [exe, "-v", "error", "-f", "lavfi", "-i",
                 "testsrc2=size=160x90:rate=30000/1001:duration=5",
                 "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-y", str(source)],
                capture_output=True, check=True, timeout=30,
            )
            (root / "plan.json").write_text(json.dumps(plan([segment(0, 4.5)])), encoding="utf-8")
            document, validation = load_validated_plan(root)
            for frame in (29, 30, 70):
                video = live.prepare_review_video(root, document, validation, frame, 5, "1/3")
                for time_s in (video.start_s, math.nextafter(video.start_s, 0.0)):
                    with self.subTest(frame=frame, time_s=time_s):
                        self.assertEqual(
                            live.review_frame_index(time_s, validation["timeline"]["duration_seconds"],
                                                    video.frame_rate_ratio),
                            frame,
                        )
                        audio = live.prepare_review_audio(root, document, validation, time_s)
                        self.assertEqual(audio.start_s, video.start_s)

    def test_review_frame_index_respects_tolerance_and_last_frame(self):
        """A folga é em quadros e não muda um instante fora dela nem o último quadro."""
        rate = Fraction(25)
        self.assertEqual(live.review_frame_index(0.03999999998, 2.0, rate), 1)
        self.assertEqual(live.review_frame_index(0.0399999999, 2.0, rate), 0)
        self.assertEqual(live.review_frame_index(2.0, 2.0, rate), 49)
        rational_rate = Fraction(30000, 1001)
        last_frame = math.ceil(Fraction(3600) * rational_rate) - 1
        last_time = float(Fraction(last_frame, 1) / rational_rate)
        self.assertEqual(live.review_frame_index(last_time, 3600, rational_rate), last_frame)
        for instant in (45, 900):
            self.assertEqual(live.review_frame_index(instant, 1838.925103, rational_rate),
                             math.floor(Fraction(instant) * rational_rate))
        for value in (True, -1, float("nan"), float("inf"), 2.1):
            with self.subTest(value=value), self.assertRaises(live.CliError):
                live.review_frame_index(value, 2.0, rate)
    def test_real_encoder_priming_is_observed_in_the_same_encode(self):
        ffmpeg = str(dependencies.resolve_executable('ffmpeg'))
        cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
               'sine=frequency=1000:sample_rate=48000:duration=1', '-map', '0:a:0',
               '-c:a', 'aac', '-b:a', '128k', '-f', 'tee',
               '[f=mp4:movflags=+frag_keyframe+empty_moov+default_base_moof]pipe:1|[f=framecrc]pipe:2']
        proc = subprocess.run(cmd, capture_output=True, timeout=30, check=True)
        self.assertIn(b'moov', proc.stdout)
        info = live.read_review_priming(io.BytesIO(proc.stderr))
        self.assertEqual(info.time_base, Fraction(1, 48000))
        self.assertGreater(info.samples, 0)
        self.assertEqual(info.offset_seconds, -Fraction(info.samples, 48000))

    def test_priming_refuses_real_encoder_with_incompatible_sample_rate(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        command = [exe, "-v", "error", "-f", "lavfi", "-i",
                   "sine=frequency=1000:sample_rate=44100:duration=1", "-map", "0:a:0",
                   "-c:a", "aac", "-ar", "44100", "-f", "framecrc", "pipe:1"]
        result = subprocess.run(command, capture_output=True, check=True, timeout=30)
        with self.assertRaises(ValueError):
            live.read_review_priming(io.BytesIO(result.stdout))

    def test_same_encoded_packets_match_after_observed_priming_compensation(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            audio = live.prepare_review_audio(root, doc, validation, 0)
            with live.filter_script(root, audio) as script:
                outputs = live.review_audio_output_arguments(audio)
                outputs[-1] += "|[f=ipod]reference.m4a"
                result = subprocess.run([exe, *live.live_arguments(audio, script, outputs)],
                                        cwd=root, capture_output=True, check=True, timeout=60)
            priming = live.read_review_priming(io.BytesIO(result.stderr))
            (root / "fragmented.mp4").write_bytes(result.stdout)
            def decode(name):
                return subprocess.run([exe, "-v", "error", "-i", str(root / name), "-map", "0:a:0",
                                       "-ac", "2", "-ar", "48000", "-f", "f32le", "pipe:1"],
                                      capture_output=True, check=True, timeout=30).stdout
            fragmented, reference = decode("fragmented.mp4"), decode("reference.m4a")
            skip_bytes = priming.samples * 2 * 4
            self.assertTrue(reference)
            self.assertEqual(fragmented[skip_bytes:skip_bytes + len(reference)], reference)

    def test_audio_transport_emits_media_before_encoder_finishes(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            audio = live.prepare_review_audio(root, doc, validation, 0)
            command = [exe, "-v", "error", "-re", "-f", "lavfi", "-i",
                       "sine=frequency=1000:sample_rate=48000:duration=30", "-filter_complex",
                       f"[0:a]anull[{audio.graph.audio_label}]", *live.review_audio_output_arguments(audio)]
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            received, completed = bytearray(), threading.Event()
            def read_video():
                while True:
                    data = proc.stdout.read1(4096)
                    if not data:
                        return
                    received.extend(data)
                    cursor = 0
                    kinds = []
                    while cursor + 8 <= len(received):
                        size = int.from_bytes(received[cursor:cursor + 4], "big")
                        if size < 8 or cursor + size > len(received):
                            break
                        kinds.append(bytes(received[cursor + 4:cursor + 8]))
                        cursor += size
                    if b"moof" in kinds and b"mdat" in kinds:
                        completed.set()
                        return
            reader = threading.Thread(target=read_video, daemon=True)
            drain = threading.Thread(target=lambda: proc.stderr.read(), daemon=True)
            reader.start(); drain.start()
            try:
                self.assertTrue(completed.wait(5), "o fluxo nao publicou dados de audio enquanto ativo")
                self.assertIsNone(proc.poll())
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
                reader.join(5); drain.join(5)
                proc.stdout.close(); proc.stderr.close()

    def test_priming_rejects_missing_and_incompatible_metadata(self):
        for data in (b'', b'#tb 0: 1/0\n', b'#tb 0: 1/48000\n0,0,0,1024,2,0\n'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                live.read_review_priming(io.BytesIO(data))


    def test_adjacent_windows_match_continuous_content_with_mixed_rates(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            for name, rate in (("main", "30000/1001"), ("other", "25")):
                subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc2=size=160x90:rate={rate}:duration=5", "-c:v", "libx264",
                                "-pix_fmt", "yuv420p", "-an", "-y", str(root / "sources" / f"{name}.mp4")],
                               capture_output=True, check=True, timeout=30)
            first = segment(0.13, 2.83, mode="mute", tracks=[])
            second = segment(0.17, 3.37, mode="mute", tracks=[])
            second["video"]["source_id"] = "other"
            doc = plan([first, second], sources=[{"id":"main", "kind":"video", "path":"sources/main.mp4"},
                                                  {"id":"other", "kind":"video", "path":"sources/other.mp4"}])
            (root / "plan.json").write_text(json.dumps(doc), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            def render(first_frame, count):
                state = live.prepare_review_video(root, doc, validation, first_frame, count, "1/3")
                with live.filter_script(root, state) as script:
                    out = ["-map", f"[{state.graph.video_label}]", "-r", "30000/1001",
                           "-frames:v", str(count), "-an", "-f", "framemd5", "pipe:1"]
                    result = subprocess.run([exe, *live.live_arguments(state, script, out)],
                                            capture_output=True, check=True, timeout=60)
                return [row[2] for row in parse_framemd5(result.stdout.decode())]
            continuous = render(0, 150)
            joined = render(0, 70) + render(70, 40) + render(110, 40)
            self.assertEqual(len(continuous), 150)
            self.assertEqual(joined, continuous)
            # Motion em fonte de outra taxa usa o mesmo relogio apos o corte e o seek.
            doc["segments"][1]["video"]["motion"] = {
                "from": {"x": 0.5, "y": 0.5, "zoom": 1},
                "to": {"x": 0.7, "y": 0.4, "zoom": 1.8},
            }
            (root / "plan.json").write_text(json.dumps(doc), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            self.assertEqual(render(0, 70) + render(70, 40) + render(110, 40), render(0, 150))
            doc["layers"] = [{"type":"video", "source_id":"other", "in_s":0.17, "out_s":3.17,
                              "start_s":1, "end_s":4, "x":0.2, "y":0.2, "width":0.5,
                              "height":0.5, "fit":"contain"}]
            (root / "plan.json").write_text(json.dumps(doc), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            self.assertEqual(render(0, 70) + render(70, 40) + render(110, 40), render(0, 150))

    def test_off_grid_cut_keeps_every_requested_frame(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            source = root / "sources" / "main.mp4"
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=30000/1001:duration=12", "-c:v", "libx264",
                            "-g", "50", "-pix_fmt", "yuv420p", "-an", "-y", str(source)],
                           capture_output=True, check=True, timeout=30)
            doc = plan([segment(1.001, 5.038367, mode="mute", tracks=[]),
                        segment(6.3063, 10.9109, mode="mute", tracks=[])])
            (root / "plan.json").write_text(json.dumps(doc), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            def render(start, count):
                state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                with live.filter_script(root, state) as script:
                    output = ["-map", f"[{state.graph.video_label}]", "-r", str(state.frame_rate_ratio),
                              "-frames:v", str(count), "-an", "-f", "framemd5", "pipe:1"]
                    raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                         capture_output=True, check=True, timeout=30).stdout
                return [row[2] for row in parse_framemd5(raw.decode())]
            whole = render(0, 250)
            middle = render(41, 150)
            self.assertEqual(len(whole), 250)
            self.assertEqual(len(middle), 150)
            self.assertEqual(middle, whole[41:191])

    def test_source_frame_origin_uses_integer_pts_at_rounding_boundary(self):
        """A origem é o primeiro quadro que o `trim` do grafo (e da full) mantém, não o do instante exato.

        O `trim` arredonda o `start` ao tick da base do stream (1/30000): o quadro 4 (PTS 4004, instante
        0,13346667 s) é mantido por `start=0.133467`, que o plano grava 0,33 us depois dele. A expectativa
        anterior (quadro 5, por comparação exata do instante) divergia da full e ancorava o segmento no
        quadro errado (S04E41, quadro 1348); o oráculo agora é o próprio `trim` do FFmpeg.
        """
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            source = root / "sources" / "main.mp4"
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=30000/1001:duration=1", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", "-an", "-y", str(source)], capture_output=True, check=True)

            def first_kept_by_trim(start):
                shown = subprocess.run([exe, "-hide_banner", "-i", str(source), "-vf", f"trim=start={start},showinfo",
                                        "-f", "null", "-"], capture_output=True, check=True).stderr.decode()
                return Fraction(int(re.search(r"n:\s*0 pts:\s*(\d+)", shown).group(1)), 30000)

            for position, frame in ((0.133467, 4), (0.133466, 4), (0.1335, 5), (0.1334, 4)):
                with self.subTest(position=position):
                    actual = live._review_first_source_pts(str(source), position, 1.0)
                    self.assertEqual(actual, Fraction(frame * 1001, 30000))
                    self.assertEqual(actual, first_kept_by_trim(position))

    def test_source_pts_with_nonzero_container_origin_remain_relative_to_media_start(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            source = root / "sources" / "main.mp4"
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=25:duration=5", "-c:v", "libx264", "-g", "50",
                            "-output_ts_offset", "5", "-pix_fmt", "yuv420p", "-an", "-y", str(source)],
                           capture_output=True, check=True, timeout=30)
            self.assertEqual(live._review_first_source_pts(str(source), 0.0, 5.0), Fraction(0))
            self.assertEqual(live._review_keyframe(str(source), 3.1), 2.0)
            (root / "plan.json").write_text(json.dumps(plan([segment(0, 4.8, mode="mute", tracks=[])])), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            def render(start, count):
                state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                with live.filter_script(root, state) as script:
                    output = ["-map", f"[{state.graph.video_label}]", "-r", "25", "-frames:v", str(count),
                              "-an", "-f", "framemd5", "pipe:1"]
                    raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                         capture_output=True, check=True, timeout=30).stdout
                return [row[2] for row in parse_framemd5(raw.decode())]
            self.assertEqual(render(50, 50), render(0, 100)[50:100])

    def test_text_layer_is_identical_across_review_window_boundaries(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            def render(start, count):
                state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                with live.filter_script(root, state) as script:
                    output = ["-map", f"[{state.graph.video_label}]", "-r", str(state.frame_rate_ratio),
                              "-frames:v", str(count), "-an", "-f", "framemd5", "pipe:1"]
                    result = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                            capture_output=True, check=True, timeout=60)
                return [row[2] for row in parse_framemd5(result.stdout.decode())]
            whole = render(0, 40)
            parts = render(0, 10) + render(10, 10) + render(20, 20)
            self.assertEqual(parts, whole)

    def test_seek_in_long_segment_uses_keyframe_and_matches_continuous_frames(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=25:duration=15", "-c:v", "libx264",
                            "-g", "50", "-pix_fmt", "yuv420p", "-an", "-y",
                            str(root / "sources" / "main.mp4")], capture_output=True, check=True, timeout=30)
            doc = plan([segment(0.13, 14.13, mode="mute", tracks=[])])
            (root / "plan.json").write_text(json.dumps(doc), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            def render(start, count):
                state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                with live.filter_script(root, state) as script:
                    output = ["-map", f"[{state.graph.video_label}]", "-r", "25", "-frames:v", str(count),
                              "-an", "-f", "framemd5", "pipe:1"]
                    result = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                            capture_output=True, check=True, timeout=60)
                return state, [row[2] for row in parse_framemd5(result.stdout.decode())]
            _, whole = render(0, 300)
            state, part = render(250, 50)
            self.assertTrue(any(window and window.seek_s > 0 for window in state.graph.input_windows))
            self.assertEqual(part, whole[250:300])

    def test_video_layer_keeps_content_when_seek_is_inside_layer(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=25:duration=15", "-c:v", "libx264",
                            "-g", "50", "-pix_fmt", "yuv420p", "-an", "-y",
                            str(root / "sources" / "main.mp4")], capture_output=True, check=True, timeout=30)
            layer = {"type":"video", "source_id":"main", "in_s":1.13, "out_s":13.13,
                     "start_s":1, "end_s":13, "x":0.2, "y":0.2, "width":0.5, "height":0.5,
                     "fit":"contain"}
            (root / "plan.json").write_text(json.dumps(plan([segment(.13, 14.13, mode="mute", tracks=[])],
                                                           layers=[layer])), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            def render(start, count):
                state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                with live.filter_script(root, state) as script:
                    output = ["-map", f"[{state.graph.video_label}]", "-r", "25", "-frames:v", str(count),
                              "-an", "-f", "framemd5", "pipe:1"]
                    result = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                            capture_output=True, check=True, timeout=60)
                return [row[2] for row in parse_framemd5(result.stdout.decode())]
            self.assertEqual(render(250, 50), render(0, 300)[250:300])

    def test_video_eof_far_before_requested_end_is_not_hidden_by_frame_hold(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            source = root / "sources" / "main.mp4"
            def write_source(duration):
                subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                                f"testsrc2=size=160x90:rate=25:duration={duration}", "-c:v", "libx264",
                                "-g", "50", "-pix_fmt", "yuv420p", "-an", "-y", str(source)],
                               capture_output=True, check=True, timeout=30)
            write_source(15)
            (root / "plan.json").write_text(json.dumps(plan([segment(.13, 14.13, mode="mute", tracks=[])])),
                                            encoding="utf-8")
            doc, validation = load_validated_plan(root)
            # Simula fonte substituida apos a validacao, apenas no trabalho descartavel.
            write_source(3)
            state = live.prepare_review_video(root, doc, validation, 0, 150, "1/3")
            with live.filter_script(root, state) as script:
                output = ["-map", f"[{state.graph.video_label}]", "-r", "25", "-frames:v", "150",
                          "-an", "-f", "framemd5", "pipe:1"]
                raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                     capture_output=True, check=True, timeout=30).stdout
            frames = parse_framemd5(raw.decode())
            self.assertGreater(len(frames), 0)
            self.assertLess(len(frames), state.frame_count)

    def test_motion_and_reframe_keep_content_after_keyframe_seek(self):
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            subprocess.run([exe, "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=160x90:rate=25:duration=15", "-c:v", "libx264",
                            "-g", "50", "-pix_fmt", "yuv420p", "-an", "-y",
                            str(root / "sources" / "main.mp4")], capture_output=True, check=True, timeout=30)
            variants = [
                {"motion":{"from":{"x":0.5,"y":0.5,"zoom":1}, "to":{"x":0.7,"y":0.4,"zoom":1.8}}},
                {"reframe":{"keyframes":[{"t_s":0,"x":0.3,"y":0.4,"zoom":1,"interpolation":"ease"},
                                         {"t_s":14,"x":0.7,"y":0.6,"zoom":2,"interpolation":"linear"}]}}
            ]
            for variant in variants:
                item = segment(0.13, 14.13, mode="mute", tracks=[])
                item["video"].update({"fit":"crop", **variant})
                (root / "plan.json").write_text(json.dumps(plan([item])), encoding="utf-8")
                doc, validation = load_validated_plan(root)
                def render(start, count):
                    state = live.prepare_review_video(root, doc, validation, start, count, "1/3")
                    with live.filter_script(root, state) as script:
                        output = ["-map", f"[{state.graph.video_label}]", "-r", "25", "-frames:v", str(count),
                                  "-an", "-f", "framemd5", "pipe:1"]
                        result = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                                capture_output=True, check=True, timeout=60)
                    return [row[2] for row in parse_framemd5(result.stdout.decode())]
                with self.subTest(variant=list(variant)):
                    self.assertEqual(render(250, 50), render(0, 300)[250:300])

    def test_review_encoder_arguments_preserve_ratio_and_one_audio_encode(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            video = live.prepare_review_video(root, doc, validation, 0, 10, "1/3")
            args = live.review_video_output_arguments(video)
            self.assertEqual(args[args.index("-r") + 1], str(video.frame_rate_ratio))
            self.assertIn("-an", args)
            audio = live.prepare_review_audio(root, doc, validation, 0)
            args = live.review_audio_output_arguments(audio)
            self.assertEqual(args.count("-c:a"), 1)
            self.assertEqual(args[args.index("-f") + 1], "tee")
            self.assertIn("framecrc", args[-1])

    def test_encoded_review_video_has_rational_pts_and_requested_frame_count(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        exe = str(dependencies.resolve_executable("ffmpeg"))
        probe = str(dependencies.resolve_executable("ffprobe"))
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            state = live.prepare_review_video(root, doc, validation, 0, 10, "1/3")
            with live.filter_script(root, state) as script:
                result = subprocess.run([exe, *live.live_arguments(state, script, live.review_video_output_arguments(state))],
                                        capture_output=True, check=True, timeout=60)
            output = root / "video.mp4"
            output.write_bytes(result.stdout)
            info = json.loads(subprocess.run([probe, "-v", "error", "-select_streams", "v:0", "-show_packets",
                                              "-show_streams", "-show_entries", "packet=pts_time:stream=codec_name,avg_frame_rate",
                                              "-of", "json", str(output)], capture_output=True, check=True).stdout)
            pts = sorted(float(p["pts_time"]) for p in info["packets"])
            self.assertEqual(len(pts), 10)
            self.assertEqual(info["streams"][0]["codec_name"], "h264")
            for i, timestamp in enumerate(pts):
                self.assertAlmostEqual(timestamp, float(i / state.frame_rate_ratio), places=5)

    def test_audio_with_j_l_cuts_and_loop_matches_continuous_av_graph(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "e2e"
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            image = Path(__file__).resolve().parent / "fixtures" / "phase-1" / "images" / "alpha.png"
            shutil.copyfile(image, root / "sources" / "alpha.png")
            document = json.loads((fixture / "plan.json").read_text(encoding="utf-8"))
            document["audio_processing"]["normalize_loudness"] = True
            document["audio_processing"]["limiter"]["enabled"] = True
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            doc, validation = load_validated_plan(root)
            for start in (0.0, 0.8):
                with self.subTest(start=start):
                    visual = live.prepare_live(root, doc, validation, start, "1/3")
                    audio = live.prepare_review_audio(root, doc, validation, start)
                    with live.filter_script(root, visual) as script:
                        outputs = ["-map", f"[{visual.graph.video_label}]", "-f", "null", "NUL",
                                   "-map", f"[{visual.graph.audio_label}]", "-f", "f32le", "pipe:1"]
                        ref = subprocess.run([exe, *live.live_arguments(visual, script, outputs)],
                                             capture_output=True, check=True, timeout=60).stdout
                    with live.filter_script(root, audio) as script:
                        outputs = ["-map", f"[{audio.graph.audio_label}]", "-f", "f32le", "pipe:1"]
                        got = subprocess.run([exe, *live.live_arguments(audio, script, outputs)],
                                             capture_output=True, check=True, timeout=60).stdout
                    self.assertTrue(ref)
                    self.assertEqual(got, ref)

    def test_audio_only_matches_continuous_av_graph_with_processing(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        with live_workdir() as root:
            shutil.copytree(fixture / "sources", root / "sources", dirs_exist_ok=True)
            shutil.copyfile(fixture / "plan.json", root / "plan.json")
            doc, validation = load_validated_plan(root)
            visual = live.prepare_live(root, doc, validation, 0.0, "1/3")
            audio = live.prepare_review_audio(root, doc, validation, 0.0)
            self.assertEqual(audio.duration_s, validation["timeline"]["duration_seconds"])
            self.assertFalse(any(token in audio.graph.filter_complex for token in ("drawtext=", "[vconcat]")))
            # Phase 15 (D2): sem `loudnorm`; o plano normaliza por ganho estático antes do limiter e termina no `asetpts`.
            self.assertNotIn("loudnorm", audio.graph.filter_complex)
            self.assertIn("asetpts=round(N/SR/TB)", audio.graph.filter_complex)
            self.assertIn("alimiter=", audio.graph.filter_complex)
            exe = str(dependencies.resolve_executable("ffmpeg"))
            with live.filter_script(root, visual) as script:
                outputs = ["-map", f"[{visual.graph.video_label}]", "-f", "null", "NUL",
                           "-map", f"[{visual.graph.audio_label}]", "-f", "f32le", "pipe:1"]
                ref = subprocess.run([exe, *live.live_arguments(visual, script, outputs)],
                                     capture_output=True, check=True, timeout=60).stdout
            with live.filter_script(root, audio) as script:
                outputs = ["-map", f"[{audio.graph.audio_label}]", "-f", "f32le", "pipe:1"]
                result = subprocess.run([exe, *live.live_arguments(audio, script, outputs)],
                                        capture_output=True, check=True, timeout=60).stdout
            self.assertTrue(ref)
            self.assertEqual(result, ref)


class ReviewGridFidelityTests(unittest.TestCase):
    """A janela da revisão preenche exatamente os quadros da grade racional (defeito do S04E41, quadro 1348).

    O plano grava `in_s`/`out_s` com 6 casas, então um corte "no quadro" cai alguns décimos de microssegundo
    antes ou depois do instante do quadro, e o `trim` do FFmpeg arredonda o início ao tick da fonte: um
    `in_s` 0,33 us depois do quadro N ainda mantém o quadro N. A origem do segmento na revisão comparava o
    instante exato, tratava o quadro N como anterior ao corte e ancorava o resto um quadro adiante, e a
    janela saía com um quadro a menos (149 de 150 no S04E41) e o conteúdo dos quadros deslocado. Os
    fixtures reproduzem essa geometria em 29,97 fps, em H.264 e HEVC com B-frames. O oráculo de conteúdo é a
    própria full: os quadros de cada segmento renderizados sozinhos, no mesmo canvas, pelo grafo sem janela
    de tempo, ocupando a grade do segmento (`ceil(fim * taxa) - ceil(inicio * taxa)` quadros, o último
    repetido quando a fonte tem um a menos que a grade, nunca o primeiro nem com lacuna).
    """

    RATE = Fraction(30000, 1001)
    # A: 30 quadros exatos, a grade do segmento seguinte começa em 30,00000 quadros.
    # B: geometria do segmento 10 do S04E41: `in_s` 0,33 us antes do quadro 62 e `out_s` 0,33 us depois do
    #    127 (excluído pelo `trim`): 65 quadros de fonte para 66 da grade, que repõe o último.
    # C: geometria do segmento 11: `in_s` 0,33 us depois do quadro 100 (mantido pelo `trim`) e `out_s`
    #    exatamente no quadro 150 (excluído), com a grade começando em 95,00002 quadros.
    # D: corte em meio de quadro nas duas pontas.
    CUTS = ((0.0, 1.001), (2.068733, 4.237567), (3.336667, 5.005), (5.7057, 7.007))
    CODECS = (
        ("h264", ["-c:v", "libx264", "-g", "50", "-bf", "2"]),
        ("hevc", ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                  "log-level=error:keyint=50:min-keyint=50:bframes=3"]),
    )

    @staticmethod
    def _make_source(path, options, audio=False):
        """Fonte sintética 160x90 a 29,97 quadros em 9 s; com `audio` leva um seno AAC (legendas mapeiam por áudio)."""
        sound = (["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=9", "-c:a", "aac"]
                 if audio else ["-an"])
        subprocess.run(
            [str(dependencies.resolve_executable("ffmpeg")), "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=160x90:rate=30000/1001:duration=9", *sound, *options, "-pix_fmt", "yuv420p",
             "-y", str(path)], capture_output=True, check=True, timeout=60)

    def _raw_frames(self, root, state):
        """Quadros que o grafo da revisão entrega (sem `-r`, sem `-frames:v`): `[(índice na grade, md5)]`."""
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live.filter_script(root, state) as script:
            output = ["-map", f"[{state.graph.video_label}]", "-fps_mode", "passthrough", "-an",
                      "-f", "framemd5", "pipe:1"]
            raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                 capture_output=True, check=True, timeout=60).stdout.decode()
        time_base = Fraction(re.search(r"#tb 0: (\d+/\d+)", raw).group(1))
        return [(round(pts * time_base * self.RATE), digest) for pts, _, digest in parse_framemd5(raw)]

    def _encoded_frame_count(self, root, state):
        """`nb_read_frames` da janela codificada pelo caminho do produto (`-r` e `-frames:v` da revisão)."""
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live.filter_script(root, state) as script:
            encoded = subprocess.run(
                [exe, *live.live_arguments(state, script, live.review_video_output_arguments(state))],
                capture_output=True, check=True, timeout=60).stdout
        target = root / "janela.mp4"
        target.write_bytes(encoded)
        info = json.loads(subprocess.run(
            [str(dependencies.resolve_executable("ffprobe")), "-v", "error", "-count_frames", "-select_streams",
             "v:0", "-show_entries", "stream=nb_read_frames", "-of", "json", str(target)],
            capture_output=True, check=True, timeout=30).stdout)
        return int(info["streams"][0]["nb_read_frames"])

    def _oracle(self, root, document, validation):
        """Conteúdo esperado de cada quadro da grade: os quadros da full de cada segmento na grade dele."""
        expected = []
        for index, timeline in enumerate(validation["timeline"]["segments"]):
            (root / "plan.json").write_text(json.dumps({**document, "segments": [document["segments"][index]]}),
                                            encoding="utf-8")
            alone, alone_validation = load_validated_plan(root)
            first = live.prepare_review_video(root, alone, alone_validation, 0, 1, "full")
            graph = build_ffmpeg_graph(live._without_audio(alone), alone_validation, canvas_width=first.width,
                                       canvas_height=first.height, windows=False)
            state = replace(first, graph=graph)
            exe = str(dependencies.resolve_executable("ffmpeg"))
            with live.filter_script(root, state) as script:
                output = ["-map", f"[{graph.video_label}]", "-fps_mode", "passthrough", "-an", "-f", "framemd5",
                          "pipe:1"]
                raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                                     capture_output=True, check=True, timeout=60).stdout.decode()
            frames = [digest for _, _, digest in parse_framemd5(raw)]
            slots = (math.ceil(Fraction(str(timeline["end_s"])) * self.RATE)
                     - math.ceil(Fraction(str(timeline["start_s"])) * self.RATE))
            expected.extend((frames + [frames[-1]] * slots)[:slots])
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return expected

    def test_window_has_exactly_the_grid_frames_when_cuts_fall_off_the_frame_grid(self):
        """A janela inteira sai com a contagem da grade e o conteúdo da full por segmento, em H.264 e HEVC.

        Cobre a contagem do grafo cru e da janela codificada pelo caminho do produto (`nb_read_frames`), os
        índices contínuos da grade e o `framemd5` quadro a quadro contra o oráculo da full.
        """
        for codec, options in self.CODECS:
            with self.subTest(codec=codec), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4", options)
                document = plan([segment(start, end, mode="mute", tracks=[]) for start, end in self.CUTS])
                (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
                document, validation = load_validated_plan(root)
                total = math.ceil(Fraction(str(validation["timeline"]["duration_seconds"])) * self.RATE)
                expected = self._oracle(root, document, validation)
                self.assertEqual(len(expected), total)

                whole = live.prepare_review_video(root, document, validation, 0, total, "full")
                self.assertEqual(whole.frame_count, total)
                raw = self._raw_frames(root, whole)
                self.assertEqual([index for index, _ in raw], list(range(total)))
                self.assertEqual([digest for _, digest in raw], expected)
                self.assertEqual(self._encoded_frame_count(root, whole), total)

    def test_adjacent_windows_join_without_omitted_or_repeated_frame_when_cuts_fall_off_the_grid(self):
        """Emendas no corte, dentro do segmento B e no segmento C reproduzem a grade contínua, quadro a quadro."""
        for codec, options in self.CODECS:
            with self.subTest(codec=codec), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4", options)
                document = plan([segment(start, end, mode="mute", tracks=[]) for start, end in self.CUTS])
                (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
                document, validation = load_validated_plan(root)
                total = math.ceil(Fraction(str(validation["timeline"]["duration_seconds"])) * self.RATE)
                expected = self._oracle(root, document, validation)
                joined = []
                points = (0, 30, 66, 96, 125, total)
                for start, end in zip(points, points[1:]):
                    count = end - start
                    state = live.prepare_review_video(root, document, validation, start, count, "full")
                    self.assertEqual(state.frame_count, count)
                    window = self._raw_frames(root, state)
                    self.assertEqual([index for index, _ in window], list(range(count)), (start, count))
                    self.assertEqual(self._encoded_frame_count(root, state), count, (start, count))
                    joined.extend(digest for _, digest in window)
                self.assertEqual(joined, expected)


    def _assert_windows_match_full(self, root, document, windows):
        """Cada janela `(primeiro, contagem)` do plano sai com os quadros da full (oráculo por segmento) nessa posição."""
        document, validation = load_validated_plan(root)
        expected = self._oracle(root, document, validation)
        for start, count in windows:
            with self.subTest(window=(start, count)):
                state = live.prepare_review_video(root, document, validation, start, count, "full")
                self.assertEqual(state.frame_count, count)
                raw = self._raw_frames(root, state)
                self.assertEqual([index for index, _ in raw], list(range(count)))
                self.assertEqual([digest for _, digest in raw], expected[start:start + count])
                self.assertEqual(self._encoded_frame_count(root, state), count)

    def test_window_prepares_when_cursor_falls_microseconds_before_a_keyframe(self):
        """O cursor 0,3 a 40 us antes do quadro-chave 50 (GOP fixo de 50) não impede o preparo da janela.

        O `ffprobe` arredonda o cursor ao tick da fonte (1/30000) e devolve o quadro-chave desse tick; a
        sonda recusava com `MEDIA_PROBE_FAILED` por comparar o quadro-chave com o cursor exato (S04E41,
        janelas 2848 e 2998). A 40 us (mais de um tick) e a 18 e 28 ms (dentro do atraso de reordenação dos
        B-frames, cujo seek é por DTS e devolve esse quadro-chave) a sonda procura o quadro-chave anterior.
        """
        for codec, options in self.CODECS:
            for in_s in (1.668334, 1.668333, 1.668331, 1.66832, 1.668297, 1.66829, 1.65, 1.64):
                with self.subTest(codec=codec, in_s=in_s), live_workdir() as root:
                    self._make_source(root / "sources" / "main.mp4", options)
                    document = plan([segment(in_s, round(in_s + 2.002, 6), mode="mute", tracks=[])])
                    (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
                    self._assert_windows_match_full(root, document, [(0, 60)])

    def test_window_starting_on_a_keyframe_frame_prepares_and_matches_the_full(self):
        """Janela que começa exatamente num quadro-chave (50, 100, 150) prepara, sem depender do ruído do float."""
        for codec, options in self.CODECS:
            with self.subTest(codec=codec), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4", options)
                document = plan([segment(0.0, 8.0, mode="mute", tracks=[])])
                (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
                self._assert_windows_match_full(root, document, [(50, 40), (100, 40), (150, 40), (200, 40)])

    def test_window_whose_first_frame_precedes_a_keyframe_in_the_anchored_grid_keeps_it(self):
        """O quadro-chave é anterior ao quadro da primeira vaga na grade ancorada, não ao cursor do plano.

        O segmento A dura 30 quadros mais 2 us, então o início do segmento B no plano (30,00006 quadros) cai
        logo depois do quadro 30 e a grade de B começa na vaga 31 (a de A tem 31 vagas e repõe o último).
        B parte do quadro 20 da fonte, então a vaga 60 mostra o quadro 49 e o cursor do plano
        (`in_s + T - início`, 49,99994) cai 2 us antes do quadro-chave 50: a leitura em ticks já aceita o
        quadro-chave 50, mas decodificar a partir dele perderia o quadro 49 da primeira vaga (S04E41, janelas
        2848 e 2998: 149 de 150). O quadro-chave tem de ser o 0, anterior ao quadro 49.
        """
        for codec, options in self.CODECS:
            with self.subTest(codec=codec), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4", options)
                document = plan([segment(0.0, 1.001002, mode="mute", tracks=[]),
                                 segment(0.667333, 3.670333, mode="mute", tracks=[])])
                (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
                self._assert_windows_match_full(root, document, [(60, 40), (59, 40), (61, 40), (31, 40)])

    def test_image_layer_is_present_on_the_first_frame_of_every_window(self):
        """A camada de imagem aparece já no primeiro quadro da janela, qualquer que seja a fase do início (S04E41).

        O quadro pronto da imagem fica na grade de 25 quadros por segundo e a janela o punha em
        `round(T / TB)`: com T a mais da metade de um quadro de 25 depois do último tick, o primeiro quadro da
        imagem vinha depois de T e o `overlay` entregava o primeiro quadro da janela sem a camada (a barra
        preta do S04E41 piscava na emenda, janela 9898). Hoje a imagem é um quadro único com PTS zero guardado
        pelo `overlay` (`eof_action=repeat`), então já existe antes do início de qualquer janela.
        """
        image = Path(__file__).resolve().parent / "fixtures" / "phase-1" / "images" / "alpha.png"
        with live_workdir() as root:
            self._make_source(root / "sources" / "main.mp4", self.CODECS[0][1])
            shutil.copyfile(image, root / "sources" / "alpha.png")
            document = plan([segment(0.0, 8.0, mode="mute", tracks=[])],
                            sources=[{"id": "main", "kind": "video", "path": "sources/main.mp4"},
                                     {"id": "alpha", "kind": "image", "path": "sources/alpha.png"}])
            document["layers"] = [{"type": "image", "source_id": "alpha", "start_s": 1.0, "end_s": 6.0,
                                   "x": 0.1, "y": 0.1, "width": 0.5, "height": 0.5, "fit": "contain"}]
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            # Inícios com fase de 25 quadros acima e abaixo de 0,5 (frações de T * 25 = n * 0,8340...).
            self._assert_windows_match_full(root, document, [(start, 8) for start in range(40, 52)])

    # Camada de texto cujo início (1,746 s) cai a 0,65 quadro da grade de 25 quadros da superfície e cujo
    # fim (4,746 s) cai a 0,65 quadro da grade de 25 e a 0,24 de 29,97: o texto tem de acabar no último quadro
    # de saída antes do fim (E8, provado na full por A1 em `tests/test_text_style.py`) e, em qualquer início de
    # janela, nos mesmos quadros da full.
    TEXT_START, TEXT_END = 1.746, 4.746
    TEXT_WINDOWS = [(0, 100), (30, 100), (45, 100), (60, 100), (100, 100), (130, 100)]

    def _text_plan(self, root, captions=False):
        document = plan([segment(0.0, 8.0, mode="keep" if captions else "mute", tracks=None if captions else [])])
        style = {"font": "Arial", "size_px": 20, "color": "#FFFFFF"}
        if captions:
            document["captions"] = {"style": style, "items": [
                {"source_id": "main", "in_s": self.TEXT_START, "out_s": self.TEXT_END, "text": "Legenda"}]}
        else:
            document["layers"] = [{"type": "text", "start_s": self.TEXT_START, "end_s": self.TEXT_END,
                                   "x": 0.05, "y": 0.4, "width": 0.9, "height": 0.3, "text": "Texto",
                                   **style, "align": "center", "wrap": True}]
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return document

    def test_text_layer_end_does_not_depend_on_the_window_start(self):
        """Em qualquer início de janela o texto aparece e some nos mesmos quadros da full (fim da camada em 4,746 s)."""
        with live_workdir() as root:
            self._make_source(root / "sources" / "main.mp4", self.CODECS[0][1])
            self._assert_windows_match_full(root, self._text_plan(root), self.TEXT_WINDOWS)

    def test_caption_end_does_not_depend_on_the_window_start(self):
        """O mesmo para a legenda queimada: as superfícies de legenda e de camada são a mesma construção."""
        with live_workdir() as root:
            self._make_source(root / "sources" / "main.mp4", self.CODECS[0][1], audio=True)
            self._assert_windows_match_full(root, self._text_plan(root, captions=True), self.TEXT_WINDOWS)


class ReviewWindowKeyTests(unittest.TestCase):
    """A chave de conteúdo da janela (passo 3 da phase 9): o que a janela mostra entra, o que ela não mostra fica fora.

    A chave nasce do grafo que a janela renderiza (semente sem os valores que só o FFprobe lê) mais a identidade
    dos arquivos que ele abre, então ela muda com tudo o que muda os quadros e não muda com o áudio, com o
    proxy, com camada ou segmento fora do trecho nem com a versão do plano ou a sessão. Os fixtures usam duas
    janelas de 5 s: A em `[0, 150)` quadros e B em `[150, 300)`.
    """

    A, B = (0, 150), (150, 150)

    def _workdir(self, root, mutate=None, captions=True):
        """Trabalho com a fonte sintética e o plano de dois segmentos com áudio, camada e legenda; `mutate` o altera.

        O rótulo da legenda no grafo carrega o índice que vem depois das camadas, então acrescentar uma camada
        muda a chave de toda janela que mostra legenda (refazer a mais é conservador, nunca servir errado):
        os casos de "camada de outra janela" usam `captions=False` para isolar o que testam.
        """
        if not (root / "sources" / "main.mp4").exists():
            ReviewGridFidelityTests._make_source(root / "sources" / "main.mp4", ReviewGridFidelityTests.CODECS[0][1],
                                                 audio=True)
        document = plan([segment(0.0, 4.0), segment(4.0, 8.0)])
        style = {"font": "Arial", "size_px": 20, "color": "#FFFFFF"}
        document["layers"] = [{"type": "text", "start_s": 1.0, "end_s": 2.0, "x": 0.05, "y": 0.4, "width": 0.9,
                               "height": 0.3, "text": "Texto A", **style, "align": "center", "wrap": True}]
        if captions:
            document["captions"] = {"style": style, "items": [
                {"source_id": "main", "in_s": 1.0, "out_s": 2.0, "text": "Legenda A"}]}
        if mutate is not None:
            mutate(document)
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return load_validated_plan(root)

    def _keys(self, root, mutate=None, resolution="1/4", captions=True):
        """`(chave de A, chave de B)` do plano, mutado ou não."""
        document, validation = self._workdir(root, mutate, captions)
        return tuple(live.review_window_key(root, document, validation, first, count, resolution)
                     for first, count in (self.A, self.B))

    def test_key_is_a_stable_digest_and_ignores_audio_other_windows_and_the_plan_version(self):
        with live_workdir() as root:
            base = self._keys(root)
            self.assertEqual(self._keys(root), base)
            self.assertRegex(base[0], r"^[0-9a-f]{64}$")
            self.assertNotEqual(base[0], base[1])

            def gain(document):
                """O áudio não é parte da janela de vídeo (P11)."""
                for segment_ in document["segments"]:
                    for track_ in segment_["audio"]["tracks"]:
                        track_["gain_db"] = -6

            def other_window(document):
                """Camada de texto que só aparece na janela B."""
                document["layers"].append({**document["layers"][0], "start_s": 7.0, "end_s": 7.5, "text": "Outro"})

            def reorder_keys(document):
                """Reescrever o plano sem mudar o conteúdo (ordem das chaves do JSON) não é mudança."""
                document["layers"][0] = dict(reversed(list(document["layers"][0].items())))

            self.assertEqual(self._keys(root, gain), base)
            self.assertEqual(self._keys(root, reorder_keys), base)
            plain = self._keys(root, captions=False)
            changed = self._keys(root, other_window, captions=False)
            self.assertEqual(changed[0], plain[0])
            self.assertNotEqual(changed[1], plain[1])

    def test_key_changes_with_everything_the_window_shows(self):
        with live_workdir() as root:
            base = self._keys(root)[0]

            def text(document):
                document["layers"][0]["text"] = "Texto B"

            def geometry(document):
                document["layers"][0]["x"] = 0.1

            def caption(document):
                document["captions"]["items"][0]["text"] = "Legenda B"

            def cut(document):
                document["segments"][0]["video"]["in_s"] = 0.5
                document["segments"][0]["audio"]["tracks"][0]["in_s"] = 0.5

            def fit(document):
                document["segments"][0]["video"]["fit"] = "crop"

            def canvas(document):
                document["profile"]["max_full_width"] = 128

            def ratio(document):
                document["profile"]["aspect_ratio"] = "9:16"
                for segment_ in document["segments"]:
                    segment_["video"]["fit"] = "crop"

            for name, mutate in (("texto", text), ("geometria", geometry), ("legenda", caption), ("corte", cut),
                                 ("ajuste", fit), ("canvas", canvas), ("proporção", ratio)):
                with self.subTest(name):
                    self.assertNotEqual(self._keys(root, mutate)[0], base)
            self.assertNotEqual(self._keys(root, resolution="1/2")[0], base)
            document, validation = self._workdir(root)
            self.assertNotEqual(live.review_window_key(root, document, validation, 0, 149, "1/4"), base)
            self.assertNotEqual(live.review_window_key(root, document, validation, 1, 150, "1/4"), base)

    def test_key_follows_the_identity_of_the_source_but_never_the_proxy(self):
        with live_workdir() as root:
            document, validation = self._workdir(root)
            base = live.review_window_key(root, document, validation, *self.A, "1/4")
            source = root / "sources" / "main.mp4"
            info = source.stat()
            import os
            os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
            document, validation = self._workdir(root)
            moved = live.review_window_key(root, document, validation, *self.A, "1/4")
            self.assertNotEqual(moved, base)
            os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
            document, validation = self._workdir(root)
            self.assertEqual(live.review_window_key(root, document, validation, *self.A, "1/4"), base)
            # A função não recebe os caminhos lidos: a janela vale igual composta do original ou do proxy.
            self.assertNotIn("read_paths", live.review_window_key.__code__.co_varnames)

    def test_equal_keys_imply_the_same_graph_the_window_renders(self):
        """Guarda contra chave que ignora algo que o grafo usa: chave igual exige o mesmo grafo real da janela."""
        with live_workdir() as root:
            def gain(document):
                for segment_ in document["segments"]:
                    for track_ in segment_["audio"]["tracks"]:
                        track_["gain_db"] = -6

            def other_window(document):
                document["layers"].append({**document["layers"][0], "start_s": 7.0, "end_s": 7.5, "text": "Outro"})

            def graph(mutate, captions):
                document, validation = self._workdir(root, mutate, captions)
                key = live.review_window_key(root, document, validation, *self.A, "1/4")
                return key, live.prepare_review_video(root, document, validation, *self.A, "1/4").graph.filter_complex

            for name, mutate, captions in (("áudio", gain, True), ("camada de outra janela", other_window, False)):
                with self.subTest(name):
                    base_key, base_graph = graph(None, captions)
                    key, rendered = graph(mutate, captions)
                    self.assertEqual(key, base_key)
                    self.assertEqual(rendered, base_graph)


class ReviewDecodeAccelerationTests(unittest.TestCase):
    """Phase 9, passo 4: NVDEC na leitura dos originais da revisão, sem mudar o stream legado (UI-01).

    `live_arguments` aceita o modo de aceleração e o padrão segue CPU: o stream e o quadro de scrub legados
    chamam sem ele e continuam sem `-hwaccel`. O que a revisão pede (`accel="gpu"`) reaproveita a montagem de
    entradas da preview e da full, com o teto de decoders simultâneos de `render/preview.py`. Quem escolhe o
    modo por janela é `live.review_decode_accel`, que só libera o NVDEC onde a igualdade com a CPU está provada.
    """

    @staticmethod
    def _state(root, windows=((0.0, 1.5), (2.0, 3.0)), codec=("libx264",), pixel_format="yuv420p", size="160x90"):
        """Plano validado sobre uma fonte sintética no codec e no formato de pixel pedidos."""
        subprocess.run(
            [str(dependencies.resolve_executable("ffmpeg")), "-v", "error", "-f", "lavfi", "-i",
             f"testsrc2=size={size}:rate=30000/1001:duration=4", "-an", "-c:v", *codec, "-pix_fmt", pixel_format,
             "-y", str(root / "sources" / "main.mp4")], capture_output=True, check=True, timeout=60)
        (root / "plan.json").write_text(json.dumps(plan([segment(a, b, mode="mute", tracks=[]) for a, b in windows])),
                                        encoding="utf-8")
        document, validation = load_validated_plan(root)
        return document, validation

    def test_live_arguments_keep_the_cpu_by_default_and_add_nvdec_only_when_asked(self):
        with live_workdir() as root:
            document, validation = self._state(root)
            state = live.prepare_review_video(root, document, validation, 0, 60, "full")
            output = live.review_video_output_arguments(state)
            with live.filter_script(root, state) as script:
                default = live.live_arguments(state, script, output)
                explicit_cpu = live.live_arguments(state, script, output, accel="cpu")
                gpu = live.live_arguments(state, script, output, accel="gpu")
            self.assertNotIn("-hwaccel", default)
            self.assertEqual(default, explicit_cpu)
            videos = sum(1 for item in gpu if item == "-i")
            self.assertEqual(gpu.count("-hwaccel"), videos)
            for index, item in enumerate(gpu):
                if item == "-hwaccel":
                    self.assertEqual(gpu[index + 1], "cuda")
                    self.assertIn("-i", gpu[index + 2:index + 6])
            # Só o que antecede o filtro muda: a saída (encoder libx264 da revisão) é a mesma.
            self.assertEqual(gpu[gpu.index(dependencies.ffmpeg_filter_option()):],
                             default[default.index(dependencies.ffmpeg_filter_option()):])
            self.assertEqual([item for item in gpu if item != "-hwaccel" and item != "cuda"],
                             [item for item in default if item != "cuda"])

    def test_the_legacy_stream_and_scrub_frame_never_use_the_gpu(self):
        """UI-01: o stream e o quadro legados chamam `live_arguments` sem aceleração, então seguem CPU."""
        with live_workdir() as root:
            document, validation = self._state(root)
            state = live.prepare_live(root, document, validation, 0, "full")
            with live.filter_script(root, state) as script:
                stream = live.stream_arguments(state, script)
                frame = live.live_arguments(state, script, live.frame_output_arguments(state))
            self.assertNotIn("-hwaccel", stream)
            self.assertNotIn("-hwaccel", frame)
            self.assertEqual(live.stream_output_arguments(state)[live.stream_output_arguments(state).index("-c:v") + 1],
                             "libx264")

    def test_nvdec_is_chosen_only_where_equality_with_the_cpu_is_proved(self):
        """P18: sem GPU ou só com proxy, CPU; H.264 e HEVC de 8 bits, sempre GPU; HEVC de 10 bits só nas frações; H.264 de 10 bits, CPU.

        O H.264 de 10 bits (High 10) cai na CPU em qualquer resolução: a regra é "NVDEC só onde a igualdade está provada" e
        não há prova para ele (a allowlist de fontes aceita H.264 em qualquer formato de pixel).
        """
        hevc = ["libx265", "-preset", "ultrafast", "-x265-params", "log-level=error:keyint=50:min-keyint=50"]
        cases = (
            ("h264", ["libx264"], "yuv420p", {"full": "gpu", "1/2": "gpu"}),
            ("hevc8", hevc, "yuv420p", {"full": "gpu", "1/2": "gpu"}),
            ("hevc10", hevc, "yuv420p10le", {"full": "cpu", "1/2": "gpu", "1/3": "gpu", "1/4": "gpu"}),
            ("h264-10", ["libx264", "-profile:v", "high10"], "yuv420p10le",
             {"full": "cpu", "1/2": "cpu", "1/3": "cpu", "1/4": "cpu"}),
        )
        for name, codec, pixel_format, expected in cases:
            with live_workdir() as root:
                document, validation = self._state(root, codec=codec, pixel_format=pixel_format)
                for resolution, accel in expected.items():
                    with self.subTest(source=name, resolution=resolution):
                        state = live.prepare_review_video(root, document, validation, 0, 30, resolution, read_paths={})
                        self.assertEqual(live.review_decode_accel(state, gpu=True), accel)
                        self.assertEqual(live.review_decode_accel(state, gpu=False), "cpu")
                with self.subTest(source=name, leitura="só proxy"):
                    proxy = root / "proxy.mp4"
                    shutil.copy2(root / "sources" / "main.mp4", proxy)
                    state = live.prepare_review_video(root, document, validation, 0, 30, "1/2",
                                                      read_paths={"main": proxy})
                    self.assertEqual(state.proxy_sources, ("main",))
                    self.assertEqual(live.review_decode_accel(state, gpu=True), "cpu")


@unittest.skipUnless(
    shutil.which("nvidia-smi") and dependencies.gpu_acceleration_available(),
    "requer GPU NVIDIA operante e FFmpeg com NVDEC e CUDA",
)
class ReviewNvdecEquivalenceTests(unittest.TestCase):
    """Os quadros da janela lidos como a revisão os lê (NVDEC onde `review_decode_accel` o libera) são os da CPU.

    A comparação é antes de qualquer encoder: a saída do grafo cru da janela da revisão, em `framemd5`, com a CPU
    e com o modo que o produto escolhe, em cortes fora da grade de quadros e com busca por quadro-chave no meio de
    um segmento. Cobre os dois lados da regra: onde o produto usa NVDEC (H.264 em `full` e em fração, HEVC de 10
    bits em fração) os quadros são iguais e o log detalhado do FFmpeg prova que o NVDEC decodificou de verdade
    (sem isso ele cairia em silêncio no decoder de software e a igualdade seria vazia); onde o produto escolhe a CPU
    (HEVC de 10 bits em `full`, onde o NVDEC diverge no plano V) o modo escolhido é `cpu` e os quadros, idênticos.
    """

    CUTS = ((0.0, 1.001), (2.068733, 3.237567), (3.336667, 4.005), (4.7057, 5.7))
    SOURCES = (
        ("h264", ["-c:v", "libx264", "-g", "50", "-bf", "2", "-pix_fmt", "yuv420p"]),
        ("hevc10", ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                    "log-level=error:keyint=50:min-keyint=50:bframes=3", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1"]),
        ("h264-10", ["-c:v", "libx264", "-profile:v", "high10", "-g", "50", "-bf", "2", "-pix_fmt", "yuv420p10le"]),
    )
    # (fonte, resolução) -> modo que o produto escolhe.
    CHOICE = {("h264", "full"): "gpu", ("h264", "1/2"): "gpu", ("hevc10", "full"): "cpu", ("hevc10", "1/2"): "gpu",
              ("hevc10", "1/3"): "gpu", ("h264-10", "full"): "cpu", ("h264-10", "1/2"): "cpu"}

    def _frames(self, root, state, accel):
        """`(md5 por quadro, log)` do grafo cru da janela, lido pelo modo de aceleração pedido."""
        exe = str(dependencies.resolve_executable("ffmpeg"))
        with live.filter_script(root, state) as script:
            output = ["-map", f"[{state.graph.video_label}]", "-fps_mode", "passthrough", "-an", "-f", "framemd5",
                      "pipe:1"]
            command = live.live_arguments(state, script, output, accel=accel)
            command[command.index("-loglevel") + 1] = "verbose"
            done = subprocess.run([exe, *command], capture_output=True, check=True, timeout=120)
        frames = [digest for _, _, digest in parse_framemd5(done.stdout.decode())]
        return frames, done.stderr.decode(errors="replace")

    def test_window_frames_read_the_way_the_product_reads_them_equal_the_cpu_frames(self):
        for name, options in self.SOURCES:
            with self.subTest(source=name), live_workdir() as root:
                subprocess.run(
                    [str(dependencies.resolve_executable("ffmpeg")), "-v", "error", "-f", "lavfi", "-i",
                     "testsrc2=size=640x360:rate=30000/1001:duration=9", "-an", *options, "-y",
                     str(root / "sources" / "main.mp4")], capture_output=True, check=True, timeout=120)
                (root / "plan.json").write_text(
                    json.dumps(plan([segment(a, b, mode="mute", tracks=[]) for a, b in self.CUTS])), encoding="utf-8")
                document, validation = load_validated_plan(root)
                for resolution in ("full", "1/2", "1/3"):
                    if (name, resolution) not in self.CHOICE:
                        continue
                    for first, count in ((0, 60), (29, 60), (60, 50), (100, 15)):
                        with self.subTest(resolution=resolution, window=(first, count)):
                            state = live.prepare_review_video(root, document, validation, first, count, resolution,
                                                              read_paths={})
                            accel = live.review_decode_accel(state, gpu=True)
                            self.assertEqual(accel, self.CHOICE[(name, resolution)])
                            cpu, _ = self._frames(root, state, "cpu")
                            chosen, log = self._frames(root, state, accel)
                            self.assertEqual(len(cpu), state.frame_count)
                            self.assertEqual(chosen, cpu)
                            if accel == "gpu":
                                self.assertIn("NVDEC capabilities", log, "o FFmpeg não decodificou pelo NVDEC")
                            else:
                                self.assertNotIn("NVDEC capabilities", log)


class ReviewFirstFrameProbeTests(unittest.TestCase):
    """Phase 9, passo 4b: o primeiro quadro da fonte sai dos pacotes, sem decodificar, com o resultado de sempre.

    `_review_first_source_pts` rodava `ffprobe -show_frames`, que decodifica do quadro-chave anterior até a posição:
    4,9 s numa fonte 4K de GOP longo (S04E41), e o preparo frio de cada janela repetia isso. O PTS do pacote é o do
    quadro, então o primeiro quadro que o `trim` mantém é o menor PTS de pacote a partir do limiar, sem decodificar. O
    oráculo dos testes é o ffprobe de quadros, independente do código do produto, e a memoização é por identidade
    da fonte (caminho, tamanho e `mtime_ns`) e posição, como o cache e o proxy.
    """

    @staticmethod
    def _make(path, rate, options, seconds=20, offset=None):
        """Fonte sintética 160x90 sem áudio, no codec e na taxa pedidos."""
        extra = ["-output_ts_offset", str(offset)] if offset is not None else []
        subprocess.run([str(dependencies.resolve_executable("ffmpeg")), "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=size=160x90:rate={rate}:duration={seconds}", "-an", *options, *extra,
                        "-pix_fmt", "yuv420p", "-y", str(path)], capture_output=True, check=True, timeout=120)

    @staticmethod
    def _oracle(path, position, end_s):
        """Primeiro quadro que o `trim` mantém, pelo ffprobe de quadros (decodifica): a definição do produto de antes."""
        exe = str(dependencies.resolve_executable("ffprobe"))
        info = json.loads(subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                                          "stream=time_base:format=start_time", "-of", "json", str(path)],
                                         capture_output=True, check=True).stdout)
        time_base, origin = Fraction(info["streams"][0]["time_base"]), Fraction(info["format"]["start_time"])
        threshold = live._ticks(Fraction(f"{float(position):.6f}"), time_base)
        origin_ticks = live._ticks(origin, time_base)
        start = float(Fraction(str(position)) + origin - time_base)
        end = float(Fraction(str(end_s)) + origin)
        out = subprocess.run([exe, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{start:.12f}%{end:.12f}",
                              "-show_frames", "-show_entries", "frame=best_effort_timestamp", "-of", "csv=p=0", str(path)],
                             capture_output=True, check=True).stdout
        for line in out.splitlines():
            pts = int(line.split(b",", 1)[0])
            if pts - origin_ticks >= threshold:
                return pts * time_base - origin
        raise AssertionError("o oráculo não achou quadro")

    @staticmethod
    def _recording():
        """Registra cada chamada de ffprobe de `live` (por `Popen` e por `run_tool`) sem alterar o que ela faz."""
        calls = []
        real_popen, real_run = subprocess.Popen, live.process.run_tool

        def popen(command, *args, **kwargs):
            if Path(str(command[0])).stem.lower() == "ffprobe":
                calls.append([str(item) for item in command])
            return real_popen(command, *args, **kwargs)

        def run_tool(tool, arguments, **kwargs):
            if tool == "ffprobe":
                calls.append([str(item) for item in arguments])
            return real_run(tool, arguments, **kwargs)

        return calls, popen, run_tool

    def _sources(self, root):
        """Fontes que cobrem GOP longo com B-frames (NTSC), HEVC com B-frames a 25 quadros e origem de contêiner deslocada."""
        h264 = root / "sources" / "h264.mp4"
        hevc = root / "sources" / "hevc.mp4"
        shifted = root / "sources" / "shifted.mp4"
        self._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
        self._make(hevc, "25", ["-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                                "log-level=error:keyint=50:min-keyint=50:bframes=3"])
        self._make(shifted, "25", ["-c:v", "libx264", "-g", "50"], seconds=8, offset=5)
        return (
            (h264, (0.0, 0.0334, 4.1, 8.008, 8.341666, 8.341667, 8.3417, 8.5, 16.683333, 19.9)),
            (hevc, (0.0, 0.04, 1.99, 2.0, 2.0000001, 7.3, 14.96, 19.9)),
            (shifted, (0.0, 0.02, 1.0, 3.1, 7.9)),
        )

    def test_first_frame_equals_the_decoded_oracle_in_every_position(self):
        """Preservação: com GOP longo, B-frames, NTSC, corte um tick de cada lado do quadro-chave e origem deslocada."""
        with live_workdir() as root:
            for path, positions in self._sources(root):
                for position in positions:
                    with self.subTest(source=path.name, position=position):
                        expected = self._oracle(path, position, 20.0)
                        self.assertEqual(live._review_first_source_pts(str(path), position, 20.0), expected)

    def test_first_frame_is_found_from_packets_without_decoding_frames(self):
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            self._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
            expected = self._oracle(h264, 8.008, 20.0)  # fora do registro: o oráculo decodifica de propósito
            calls, popen, run_tool = self._recording()
            with patch.object(subprocess, "Popen", popen), patch.object(live.process, "run_tool", run_tool):
                self.assertEqual(live._review_first_source_pts(str(h264), 8.008, 20.0), expected)
            self.assertTrue(calls)
            self.assertFalse(any("-show_frames" in call for call in calls), calls)
            self.assertTrue(any("-show_packets" in call for call in calls), calls)

    def test_first_frame_is_memoized_by_source_identity_and_position(self):
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            self._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
            clock = live._review_video_clock(str(h264))
            calls, popen, run_tool = self._recording()
            with patch.object(subprocess, "Popen", popen), patch.object(live.process, "run_tool", run_tool):
                first = live._review_first_source_pts(str(h264), 8.008, 20.0, clock)
                probed = len(calls)
                self.assertGreater(probed, 0)
                self.assertEqual(live._review_first_source_pts(str(h264), 8.008, 20.0, clock), first)
                self.assertEqual(len(calls), probed, "a mesma fonte e posição não deve sondar de novo")
                live._review_first_source_pts(str(h264), 9.0, 20.0, clock)
                self.assertGreater(len(calls), probed, "outra posição precisa sondar")
                again = len(calls)
                info = h264.stat()
                os.utime(h264, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
                self.assertEqual(live._review_first_source_pts(str(h264), 8.008, 20.0, clock), first)
                self.assertGreater(len(calls), again, "fonte alterada (mtime) não pode vir da memória")

    def test_packets_that_cannot_answer_fall_back_to_decoding_frames(self):
        """Sem PTS de pacote, pacote descartado ou corrompido, ou nenhum pacote depois do limiar: o ffprobe de quadros."""
        real_run = live.process.run_tool
        for name, output in (("sem pts", "N/A,K__\n"), ("descartado", "100,K_D\n"), ("corrompido", "100,K_C\n"),
                             ("antes do limiar", "0,K__\n")):
            with self.subTest(name), live_workdir() as root:
                h264 = root / "sources" / "h264.mp4"
                self._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"])
                expected = self._oracle(h264, 8.008, 20.0)
                calls, popen, _ = self._recording()

                def run_tool(tool, arguments, **kwargs):
                    if tool == "ffprobe" and "-show_packets" in arguments:
                        calls.append([str(item) for item in arguments])
                        return subprocess.CompletedProcess(arguments, 0, output, "")
                    return real_run(tool, arguments, **kwargs)

                with patch.object(subprocess, "Popen", popen), patch.object(live.process, "run_tool", run_tool):
                    self.assertEqual(live._review_first_source_pts(str(h264), 8.008, 20.0), expected)
                self.assertTrue(any("-show_packets" in call for call in calls), "o caminho por pacotes deveria ter sido tentado")
                self.assertTrue(any("-show_frames" in call for call in calls), "o retorno aos quadros não aconteceu")

    def test_a_position_past_the_last_frame_is_still_refused(self):
        with live_workdir() as root:
            h264 = root / "sources" / "h264.mp4"
            self._make(h264, "30000/1001", ["-c:v", "libx264", "-g", "250", "-bf", "2"], seconds=2)
            with self.assertRaises(live.CliError) as context:
                live._review_first_source_pts(str(h264), 5.0, 6.0)
            self.assertEqual(context.exception.code, "MEDIA_PROBE_FAILED")


LEGACY_AUDIO_TAIL = (
    "[aglobal]loudnorm=I=-16:LRA=7:TP=-1:linear=false:print_format=none[anormalized];"
    "[anormalized]alimiter=limit=0.891251:level=0:latency=1[alimited]"
)
"""Cauda do grafo de áudio do fixture `workflow` (e do plano de `ReviewAudioKeyTests`: alvo -16 LUFS, teto -1 dBFS),
gravada com o código ANTERIOR à phase 10, antes de a cadeia ganhar a sobreamostragem, a margem de 4 dB e o `asetpts`."""


def legacy_audio_processing_filters(audio_label, processing, gain_db=None):
    """`ffmpeg_graph._audio_processing_filters` ANTERIOR à phase 10, copiado literalmente como oráculo (A8).

    O terceiro parâmetro (`gain_db`, da phase 15) existe só para a assinatura de hoje e é ignorado: a cadeia antiga não
    tinha ganho estático, e o oráculo segue sendo a cadeia com `loudnorm`.

    Serve para reproduzir a chave e o áudio que o produto gerava antes da correção, no mesmo cache, e provar que a chave
    de hoje é outra (mesma ideia de `legacy_full_canvas` em `tests/test_aspect_ratio.py`: a regra antiga reimplementada
    aqui, sem importar a nova). Não é código do produto nem entra em nenhuma asserção do comportamento atual.
    """
    from collections.abc import Mapping
    from editor.render.ffmpeg_graph import MIN_LIMITER_DBFS, _number

    filters = []
    current = audio_label
    if bool(processing.get("normalize_loudness", False)):
        target = float(processing.get("target_lufs", -16))
        limiter = processing.get("limiter", {})
        limiter_map = limiter if isinstance(limiter, Mapping) else {}
        ceiling = float(limiter_map.get("ceiling_dbfs", -1))
        true_peak = _number(max(-9.0, min(0.0, ceiling if bool(limiter_map.get("enabled", False)) else -1.0)))
        next_label = "anormalized"
        filters.append(
            f"[{current}]loudnorm=I={_number(max(-70.0, min(-5.0, target)))}:LRA=7:TP={true_peak}:"
            f"linear=false:print_format=none[{next_label}]"
        )
        current = next_label
        if target > -5.0:
            next_label = "anormalized_target"
            filters.append(f"[{current}]volume={_number(target + 5.0)}dB[{next_label}]")
            current = next_label
    limiter_value = processing.get("limiter", {})
    if isinstance(limiter_value, Mapping) and bool(limiter_value.get("enabled", False)):
        ceiling = float(limiter_value.get("ceiling_dbfs", -1))
        limiter_dbfs = max(ceiling, MIN_LIMITER_DBFS)
        pre_gain = ceiling - limiter_dbfs
        next_label = "alimited"
        prefix = f"[{current}]volume={_number(pre_gain)}dB," if pre_gain < -0.000001 else f"[{current}]"
        limit = _number(10 ** (limiter_dbfs / 20))
        filters.append(f"{prefix}alimiter=limit={limit}:level=0:latency=1[{next_label}]")
        current = next_label
    return filters, current


class ReviewAudioKeyTests(unittest.TestCase):
    """A chave de conteúdo do áudio contínuo (passo 8b da phase 9): só o que afeta o áudio entra.

    O áudio do episódio inteiro é persistido pela chave, então ela precisa mudar com tudo o que muda o PCM (trilhas, ganhos,
    cortes J/L, processamento, fontes de áudio, encoder) e NÃO mudar com o que só mexe no vídeo (camada, `fit`, recorte de
    vídeo): a chave nasce do construtor do grafo de áudio, e o grafo real carrega janelas de decode que dependem do uso de
    vídeo da mesma fonte, então ela é calculada sobre um plano-esqueleto (vídeo fixo fora das fontes, sem camadas).
    Fixture: fonte de 9 s com som, dois segmentos curtos (a leitura cabe em janelas de decode, o que expõe a dependência).
    """

    def _workdir(self, root, mutate=None):
        """Trabalho com o plano de dois segmentos curtos de `main` (áudio mantido); `mutate` altera o documento."""
        if not (root / "sources" / "main.mp4").exists():
            ReviewGridFidelityTests._make_source(root / "sources" / "main.mp4", ReviewGridFidelityTests.CODECS[0][1],
                                                 audio=True)
        document = plan([segment(0.5, 1.5), segment(7.0, 8.0)])
        # Normalização e limiter ligados: são os filtros com histórico e os campos que a chave precisa seguir.
        document["audio_processing"] = {"normalize_loudness": True, "target_lufs": -16,
                                        "limiter": {"enabled": True, "ceiling_dbfs": -1}, "ducking": False}
        document["layers"] = [{"type": "text", "start_s": 0.2, "end_s": 1.0, "x": 0.05, "y": 0.4, "width": 0.9,
                               "height": 0.3, "text": "Texto", "font": "Arial", "size_px": 20, "color": "#FFFFFF",
                               "align": "center", "wrap": True}]
        if mutate is not None:
            mutate(document)
        (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        return load_validated_plan(root)

    def _key(self, root, mutate=None):
        document, validation = self._workdir(root, mutate)
        return live.review_audio_key(root, document, validation)

    def test_key_is_a_stable_digest_of_the_audio(self):
        with live_workdir() as root:
            base = self._key(root)
            self.assertRegex(base, r"^[0-9a-f]{64}$")
            self.assertEqual(self._key(root), base)

    def test_key_ignores_what_only_the_video_shows(self):
        """Camada, `fit`, texto e até o recorte de VÍDEO de uma fonte que também dá o áudio não mudam a chave."""
        def retitle(document):
            document["layers"][0]["text"] = "Outro texto"

        def drop_layers(document):
            document["layers"] = []

        def refit(document):
            document["segments"][0]["video"]["fit"] = "contain"

        def move_video_inside_the_source(document):
            # O vídeo passa a ler outro trecho de `main`, o áudio continua em 0,5-1,5 s: no grafo real isso muda as janelas
            # de decode da fonte (três entradas em vez de duas, e o índice `[N:a]` de cada uma), mas não uma amostra do áudio.
            document["segments"][0]["video"].update(in_s=4.0, out_s=5.0)

        def video_layer_from_the_audio_source(document):
            document["layers"].append({"type": "video", "source_id": "main", "in_s": 4.5, "out_s": 5.5, "start_s": 0.0,
                                       "end_s": 1.0, "x": 0.1, "y": 0.1, "width": 0.3, "height": 0.3, "fit": "contain"})

        with live_workdir() as root:
            base = self._key(root)
            # A armadilha existe de verdade: o grafo de áudio REAL (com janelas de decode) muda quando só o vídeo muda.
            from editor.render.ffmpeg_graph import build_review_audio_graph
            real = [build_review_audio_graph(*self._workdir(root, mutate), 0.0).filter_complex
                    for mutate in (None, move_video_inside_the_source)]
            self.assertNotEqual(real[0], real[1], "o fixture não reproduz a dependência do grafo real no vídeo")
            self._workdir(root)
            for name, mutate in (("texto", retitle), ("sem camadas", drop_layers), ("fit", refit),
                                 ("vídeo em outro trecho da mesma fonte", move_video_inside_the_source),
                                 ("camada de vídeo da fonte do áudio", video_layer_from_the_audio_source)):
                with self.subTest(change=name):
                    self.assertEqual(self._key(root, mutate), base, f"a chave mudou só porque {name} mudou")

    def test_key_changes_with_everything_the_audio_depends_on(self):
        def gain(document):
            document["segments"][0]["audio"]["tracks"][0]["gain_db"] = 3

        def trim(document):
            document["segments"][1]["audio"]["tracks"][0].update(in_s=6.0, out_s=8.5)

        def mute_a_segment(document):
            document["segments"][0]["audio"] = {"mode": "mute", "tracks": []}

        def target(document):
            document["audio_processing"]["target_lufs"] = -20

        def limiter(document):
            document["audio_processing"]["limiter"]["enabled"] = False

        with live_workdir() as root:
            base = self._key(root)
            seen = {base}
            for name, mutate in (("ganho", gain), ("recorte da trilha", trim), ("segmento mudo", mute_a_segment),
                                 ("loudness alvo", target), ("limiter", limiter)):
                with self.subTest(change=name):
                    key = self._key(root, mutate)
                    self.assertNotIn(key, seen, f"a chave não mudou com {name}")
                    seen.add(key)

    def test_key_follows_the_identity_of_the_audio_source_and_the_version_of_the_derivation(self):
        with live_workdir() as root:
            base = self._key(root)
            source = root / "sources" / "main.mp4"
            stat = source.stat()
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            self.assertNotEqual(self._key(root), base, "fonte com outra data de modificação serve o áudio antigo")
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(self._key(root), base)
            with patch.object(live, "REVIEW_AUDIO_KEY_VERSION", live.REVIEW_AUDIO_KEY_VERSION + 1):
                self.assertNotEqual(self._key(root), base)

    def test_a8_the_audio_key_changes_when_the_limiter_and_timestamp_chain_changes(self):
        """A8: com `loudnorm` e limiter, a chave de hoje difere da que a cadeia anterior à phase 10 gerava.

        A chave nasce do texto do grafo de áudio e `REVIEW_AUDIO_KEY_VERSION` não é incrementada, então trocar a cadeia
        troca a chave sozinha e o áudio persistido pela cadeia antiga deixa de ser servido. O oráculo
        (`legacy_audio_processing_filters`) reproduz a cadeia anterior sobre o mesmo plano e o mesmo arquivo de fonte.
        """
        from editor.render import ffmpeg_graph

        with live_workdir() as root:
            current = self._key(root)
            document, validation = self._workdir(root)
            current_graph = ffmpeg_graph.build_review_audio_graph(document, validation, 0.0).filter_complex
            with patch.object(ffmpeg_graph, "_audio_processing_filters", legacy_audio_processing_filters):
                before = self._key(root)
                legacy_graph = ffmpeg_graph.build_review_audio_graph(document, validation, 0.0).filter_complex
            self.assertTrue(legacy_graph.endswith(LEGACY_AUDIO_TAIL), "o oráculo não reproduz a cadeia gravada antes")
            self.assertNotEqual(current_graph, legacy_graph)
            self.assertNotEqual(current, before, "a chave não mudou com a cadeia: o áudio antigo seria servido")

    def test_a8_the_key_of_a_plan_without_loudnorm_and_limiter_is_not_touched_by_the_chain(self):
        """Preservação: sem `loudnorm` nem limiter a cadeia não acrescenta filtro, então a chave é a de antes."""
        from editor.render import ffmpeg_graph

        def plain(document):
            document["audio_processing"] = {"normalize_loudness": False, "target_lufs": -16,
                                            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False}

        with live_workdir() as root:
            current = self._key(root, plain)
            with patch.object(ffmpeg_graph, "_audio_processing_filters", legacy_audio_processing_filters):
                before = self._key(root, plain)
            self.assertEqual(current, before)

    def test_a_timeline_without_audible_audio_has_no_key(self):
        def silence(document):
            for item in document["segments"]:
                item["audio"] = {"mode": "mute", "tracks": []}

        with live_workdir() as root:
            self.assertIsNone(self._key(root, silence))

    def test_key_does_not_depend_on_the_resolution_or_the_frame_grid(self):
        """O áudio é o mesmo em toda resolução: a assinatura da função não aceita resolução nem taxa."""
        import inspect
        self.assertEqual(list(inspect.signature(live.review_audio_key).parameters), ["workdir", "document", "validation"])


class ReviewPersistedAudioTests(unittest.TestCase):
    """O áudio contínuo persistido (passo 8b): o PCM é o da full e qualquer ponto sai do disco com pré-roll.

    O arquivo é o que a pré-carga grava: o áudio do episódio inteiro numa passada desde a origem, com o mesmo grafo e o mesmo
    normalizador e limiter da full, em fMP4 AAC com um fragmento por pacote. O fixture `workflow` liga `loudnorm` e o limiter,
    que são os filtros que dependem do histórico e por isso o motivo de gerar desde a origem.
    """

    @classmethod
    def setUpClass(cls):
        cls.exe = str(dependencies.resolve_executable("ffmpeg"))
        fixture = Path(__file__).resolve().parent / "fixtures" / "workflow"
        cls._ctx = live_workdir()
        cls.root = cls._ctx.__enter__()
        shutil.copytree(fixture / "sources", cls.root / "sources", dirs_exist_ok=True)
        shutil.copyfile(fixture / "plan.json", cls.root / "plan.json")
        cls.document, cls.validation = load_validated_plan(cls.root)
        origin = live.prepare_review_audio(cls.root, cls.document, cls.validation, 0.0)
        with live.filter_script(cls.root, origin) as script:
            result = subprocess.run([cls.exe, *live.live_arguments(origin, script, live.review_audio_output_arguments(origin))],
                                    cwd=cls.root, capture_output=True, check=True, timeout=120)
        cls.encoded = result.stdout
        cls.priming = live.read_review_priming(io.BytesIO(result.stderr)).samples
        cls.file = cls.root / "continuo.m4a"
        cls.file.write_bytes(cls.encoded)
        from editor.ui import review as ui_review
        cls.review = ui_review
        cls.index = ui_review.scan_audio_fragments(cls.file)

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def _pcm_of_graph(self, render):
        """PCM f32le estéreo 48 kHz que o grafo entrega antes de qualquer codificação."""
        with live.filter_script(self.root, render) as script:
            outputs = ["-map", f"[{render.graph.audio_label}]", "-f", "f32le", "pipe:1"]
            return subprocess.run([self.exe, *live.live_arguments(render, script, outputs)],
                                  capture_output=True, check=True, timeout=120).stdout

    def _decode(self, payload):
        """PCM f32le estéreo 48 kHz do que o AAC decodifica (o decoder de referência do FFmpeg)."""
        return subprocess.run([self.exe, "-v", "error", "-f", "mp4", "-i", "pipe:0", "-map", "0:a:0", "-ac", "2",
                               "-ar", "48000", "-f", "f32le", "pipe:1"], input=payload, capture_output=True,
                              check=True, timeout=120).stdout

    def _full_pcm(self, *, as_encoded=False):
        """PCM do áudio da full: o grafo completo da montagem do instante 0, o mesmo que a full e o `ui` usam.

        O `loudnorm` entrega 192 kHz e, com o limiter ligado (o caso do fixture `workflow`), a cadeia devolve o sinal a
        48 kHz (`aresample=48000` depois do `alimiter`); sem limiter ele segue em 192 kHz. `as_encoded` leva o PCM a
        estéreo de 48 kHz como o encoder AAC o recebe (`-ar 48000`).
        """
        visual = live.prepare_live(self.root, self.document, self.validation, 0.0, "1/3")
        with live.filter_script(self.root, visual) as script:
            shape = ["-ar", "48000", "-ac", "2"] if as_encoded else []
            outputs = ["-map", f"[{visual.graph.video_label}]", "-f", "null", "NUL",
                       "-map", f"[{visual.graph.audio_label}]", *shape, "-f", "f32le", "pipe:1"]
            return subprocess.run([self.exe, *live.live_arguments(visual, script, outputs)],
                                  capture_output=True, check=True, timeout=120).stdout

    # --- O arquivo e o mapa de fragmentos ---

    def test_the_index_maps_every_packet_with_the_contiguous_ticks_the_encoder_wrote(self):
        index = self.index
        self.assertEqual(self.review.AUDIO_FRAME_SAMPLES, 1024)
        self.assertGreater(len(index.offsets), 20)
        self.assertEqual(self.encoded[4:8], b"ftyp")
        self.assertEqual(self.encoded[index.init_end - 700 + 4:index.init_end - 700 + 8], b"moov")
        self.assertEqual(index.ticks, tuple(k * 1024 for k in range(len(index.offsets))),
                         "o primeiro pacote parte de zero e cada um dura 1.024 amostras")
        self.assertEqual(self.encoded[index.offsets[0] + 4:index.offsets[0] + 8], b"moof")
        self.assertLess(index.end, len(self.encoded), "o mfra final do FFmpeg fica fora do que se entrega")
        self.assertEqual(self.encoded[index.end + 4:index.end + 8], b"mfra")
        # Cada pacote do áudio tem a duração de 1.024 amostras: pacotes por duração + o pacote de priming.
        expected = math.ceil((self.validation["timeline"]["duration_seconds"] * 48000 + self.priming) / 1024)
        self.assertLessEqual(abs(len(index.offsets) - expected), 1)

    def _patched_ticks(self, mutate):
        """Cópia do arquivo com o `tfdt` de cada fragmento trocado por `mutate(índice, tfdt)` (versão 1 de 64 bits)."""
        data = bytearray(self.encoded)
        for position, offset in enumerate(self.index.offsets):
            at = data.index(b"tfdt", offset, offset + 100)
            assert data[at + 4] == 1, "o encoder deixou de escrever tfdt de 64 bits"
            current = int.from_bytes(data[at + 8:at + 16], "big")
            data[at + 8:at + 16] = mutate(position, current).to_bytes(8, "big")
        return bytes(data)

    def test_a_file_that_is_not_the_structure_the_encoder_wrote_is_refused(self):
        broken = self.root / "quebrado.m4a"
        for name, payload in (
            ("vazio", b""),
            ("truncado no meio de um fragmento", self.encoded[:self.index.offsets[5] + 40]),
            ("sem fragmentos", self.encoded[:self.index.init_end]),
            ("caixa desconhecida", self.encoded[:self.index.init_end] + b"\x00\x00\x00\x10junkjunkjunk"),
            ("sem ftyp", b"\x00\x00\x00\x10junkjunkjunk" + self.encoded[28:]),
            ("primeiro tfdt fora de zero", self._patched_ticks(lambda i, tick: tick + 1024)),
            ("pacote repetido (tfdt igual ao anterior)", self._patched_ticks(lambda i, tick: tick if i != 7 else tick - 1024)),
            ("pacotes sobrepostos", self._patched_ticks(lambda i, tick: tick if i < 8 else tick - 100)),
        ):
            with self.subTest(case=name):
                broken.write_bytes(payload)
                with self.assertRaises(live.CliError) as context:
                    self.review.scan_audio_fragments(broken)
                self.assertEqual(context.exception.code, "PLAYBACK_FAILED")
                self.assertNotIn(str(broken), context.exception.message)

    def test_a_timestamp_jump_of_the_encoder_is_kept_and_the_cursor_after_it_is_mapped_by_the_real_ticks(self):
        """Um `tfdt` com salto continua lido como gravado, não como `k * 1024`: a leitura tolerante segue valendo.

        O S04E41 real tinha um salto de 460 amostras a 2,9 s do fim, do `loudnorm` anterior à correção do grafo de áudio
        (A5: o áudio atual sai com passos de 1.024, ver `ReviewAudioTimestampTests`); o arquivo é adulterado aqui para
        reproduzir o salto.
        """
        jump_at, jump = 40, 460
        gapped = self.root / "com-salto.m4a"
        gapped.write_bytes(self._patched_ticks(lambda i, tick: tick + (jump if i > jump_at else 0)))
        index = self.review.scan_audio_fragments(gapped)
        self.assertEqual(index.ticks[jump_at + 1] - index.ticks[jump_at], 1024 + jump)
        priming = self.priming
        # Antes do salto o mapa é o de sempre; depois dele a amostra do cursor desloca o pacote em `jump` amostras.
        self.assertEqual(index.start_for(Fraction(10 * 1024, 48000), priming), index.offsets[10])
        after = index.ticks[jump_at + 5] + 7 - priming
        self.assertEqual(index.start_for(Fraction(after, 48000), priming), index.offsets[jump_at + 4])
        in_the_gap = index.ticks[jump_at] + 1024 - priming + 100
        self.assertEqual(index.start_for(Fraction(in_the_gap, 48000), priming), index.offsets[jump_at - 1],
                         "uma amostra no salto fica no pacote anterior a ele")
        end = index.ticks[-1] + 1024 - priming
        self.assertIsNone(index.start_for(Fraction(end, 48000), priming))
        self.assertIsNotNone(index.start_for(Fraction(end - 1, 48000), priming))

    def test_the_start_fragment_gives_the_decoder_one_packet_of_preroll_and_nothing_after_the_end(self):
        index, priming = self.index, self.priming
        # Pacote k cobre as amostras `[k*1024 - priming, (k+1)*1024 - priming)`: o cursor em 0 cai no pacote 1 e o pré-roll é o 0.
        self.assertEqual(index.start_for(Fraction(0), priming), index.offsets[0])
        self.assertEqual(index.start_for(Fraction(1000, 48000), priming), index.offsets[0])
        self.assertEqual(index.start_for(Fraction(1024, 48000), priming), index.offsets[1])
        self.assertEqual(index.start_for(Fraction(5 * 1024 + 7, 48000), priming), index.offsets[5])
        last_covered = Fraction((len(index.offsets) - 1) * 1024 - priming, 48000)
        self.assertEqual(index.start_for(last_covered, priming), index.offsets[-2])
        self.assertIsNone(index.start_for(Fraction(len(index.offsets) * 1024 - priming, 48000), priming),
                          "cursor depois do último pacote é silêncio (204)")

    # --- O PCM ---

    def test_the_audio_the_job_encodes_is_the_pcm_of_the_full_from_every_point_while_the_cursor_start_is_not(self):
        """Igualdade byte a byte do PCM contínuo com o da full, e o início a frio no cursor (o fluxo antigo) diverge."""
        full = self._full_pcm()
        origin = self._pcm_of_graph(live.prepare_review_audio(self.root, self.document, self.validation, 0.0))
        self.assertTrue(full)
        self.assertEqual(origin, full, "o áudio de origem não é o da full")
        frame_bytes = 8
        cold_differs = 0
        for second in (0.0, 0.5, 1.2):
            with self.subTest(cursor_s=second):
                start = live.prepare_review_audio(self.root, self.document, self.validation, second)
                cold = self._pcm_of_graph(start)
                skip = round(start.start_s * 48000) * frame_bytes
                self.assertEqual(origin[skip:skip + 4096], full[skip:skip + 4096])
                if cold != full[skip:skip + len(cold)]:
                    cold_differs += 1
        self.assertGreaterEqual(cold_differs, 1,
                                "com loudnorm e limiter ligados o início a frio num ponto do meio devia diferir da full")

    def test_serving_from_any_point_decodes_to_the_continuous_audio_from_the_packet_that_covers_the_cursor(self):
        """O recorte `inicialização + fragmentos desde o pré-roll` decodifica igual ao arquivo inteiro, amostra a amostra."""
        whole = self._decode(self.encoded[:self.index.end])
        packet_bytes = 1024 * 8
        for second in (0.0, 0.35, 1.0, 1.7):
            with self.subTest(cursor_s=second):
                cursor = Fraction(second).limit_denominator(1000)
                offset = self.index.start_for(cursor, self.priming)
                self.assertIsNotNone(offset)
                first_packet = self.index.offsets.index(offset)
                part = self._decode(self.encoded[:self.index.init_end] + self.encoded[offset:self.index.end])
                # O primeiro pacote enviado é o pré-roll (o decoder o lê frio); do seguinte em diante é idêntico ao contínuo.
                self.assertEqual(part[packet_bytes:], whole[(first_packet + 1) * packet_bytes:])
                covering = (int(cursor * 48000) + self.priming) // 1024
                self.assertLessEqual(first_packet + 1, covering, "o pacote que cobre o cursor chegou antes do pré-roll")
                self.assertEqual(first_packet, max(0, covering - 1))

    def test_the_decoded_persisted_audio_follows_the_pcm_of_the_full_after_the_priming(self):
        """O arquivo carrega o áudio da full alinhado pelo priming (SNR do AAC), sem deslocamento."""
        import array
        full = array.array("f")
        full.frombytes(self._full_pcm(as_encoded=True))
        decoded = array.array("f")
        decoded.frombytes(self._decode(self.encoded[:self.index.end]))
        shift = self.priming * 2
        count = min(len(full), len(decoded) - shift) - 4096
        self.assertGreater(count, 48000)

        def snr(delay):
            signal = noise = 0.0
            for i in range(0, count, 3):
                a, b = full[i], decoded[i + shift + delay]
                signal += a * a
                noise += (a - b) * (a - b)
            return 10 * math.log10(signal / max(noise, 1e-30))

        aligned = snr(0)
        self.assertGreater(aligned, 12.0, f"SNR do AAC contra a full: {aligned:.1f} dB")
        for delay in (-4, 4, 2048 * 2):
            self.assertLess(snr(delay), aligned - 6, "o áudio persistido não está alinhado com a full")


class ReviewAudioTimestampTests(unittest.TestCase):
    """A5: o áudio da revisão tem `tfdt` de 1.024 amostras do começo ao fim, inclusive nos últimos 3 s.

    O `loudnorm` guarda cerca de 3 s de áudio e reemite o resto no fim com outro timestamp quando a duração da
    montagem não é múltipla de 100 ms (4,597 s aqui): um passo de `tfdt` diferente de 1.024 amostras perto do fim.
    O grafo refaz o timestamp pela contagem de amostras (`ffmpeg_graph.SAMPLE_COUNT_TIMESTAMPS`), então o áudio
    contínuo persistido (`prepare_review_audio` em 0) e o fluxo do cursor (`start_s` > 0, o da reprodução antes de o
    arquivo persistido estar pronto) saem com passos de 1.024 e o número de amostras da duração da montagem. O caso do
    limiter sozinho (sem `loudnorm`) guarda o outro defeito possível da correção: um `asetpts` sem o `round` em
    volta de `N/SR/TB` truncava para `N - 1` em alguns quadros e o `tfdt` recuava, o que `scan_audio_fragments` recusa.
    """

    DURATION_S = 4.597
    # (normalize_loudness, limiter): o `loudnorm` salta com e sem limiter; o limiter sozinho não salta.
    CASES = ((True, True), (True, False), (False, True))

    @classmethod
    def setUpClass(cls):
        from editor.ui import review as ui_review

        cls.review = ui_review
        cls.exe = str(dependencies.resolve_executable("ffmpeg"))
        cls._ctx = live_workdir()
        cls.root = cls._ctx.__enter__()
        ReviewGridFidelityTests._make_source(cls.root / "sources" / "main.mp4",
                                             ReviewGridFidelityTests.CODECS[0][1], audio=True)

    @classmethod
    def tearDownClass(cls):
        cls._ctx.__exit__(None, None, None)

    def _encode(self, normalize, limiter, start_s):
        """Áudio da revisão codificado como o produto o faz: `(LiveRender, AudioIndex, amostras de priming)`."""
        document = plan([segment(0.5, 0.5 + self.DURATION_S)])
        document["audio_processing"] = {"normalize_loudness": normalize, "target_lufs": -16,
                                        "limiter": {"enabled": limiter, "ceiling_dbfs": -2}, "ducking": False}
        (self.root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        document, validation = load_validated_plan(self.root)
        # Phase 15 (D2): quem normaliza leva o ganho estático medido da full, o mesmo da preview deste teste (`measure_timeline`
        # os registra no cache e a preview o reaproveita), em vez do `loudnorm` dinâmico de antes.
        from editor.render import loudness
        from editor.workdir import PreviewLayout
        (self.root / ".tmp").mkdir(exist_ok=True)
        measured = loudness.measure_timeline(document, validation, PreviewLayout(
            root=self.root, temporary=self.root / ".tmp", destination=self.root / "preview.mp4"))
        render = live.prepare_review_audio(self.root, document, validation, start_s,
                                           None if measured is None else measured.gain_db)
        with live.filter_script(self.root, render) as script:
            result = subprocess.run([self.exe, *live.live_arguments(render, script, live.review_audio_output_arguments(render))],
                                    cwd=self.root, capture_output=True, check=True, timeout=120)
        target = self.root / "audio.m4a"
        target.write_bytes(result.stdout)
        return render, self.review.scan_audio_fragments(target), live.read_review_priming(io.BytesIO(result.stderr)).samples

    def _assert_continuous_and_complete(self, render, index, priming):
        """Todo `tfdt` é `k * 1024` e os pacotes cobrem as amostras da montagem (sem faltar nem sobrar mais de um pacote)."""
        ticks = index.ticks
        self.assertEqual(ticks, tuple(k * 1024 for k in range(len(ticks))), "passo de tfdt diferente de 1.024 amostras")
        samples = round(render.duration_s * 48000)
        self.assertEqual(len(ticks), math.ceil((samples + priming) / 1024))
        covered = ticks[-1] + 1024 - priming
        self.assertTrue(samples <= covered < samples + 1024, f"o arquivo cobre {covered} amostras, a montagem tem {samples}")

    def test_a5_the_persisted_continuous_audio_has_1024_sample_steps_and_the_timeline_samples(self):
        """A5: o áudio contínuo persistido (origem 0) tem todo passo de `tfdt` igual a 1.024 amostras."""
        for normalize, limiter in self.CASES:
            with self.subTest(normalize_loudness=normalize, limiter=limiter):
                render, index, priming = self._encode(normalize, limiter, 0.0)
                self.assertEqual(render.start_s, 0.0)
                self._assert_continuous_and_complete(render, index, priming)

    def test_a5_the_cursor_flow_has_1024_sample_steps_and_the_samples_after_the_cursor(self):
        """A5: o fluxo do cursor (`prepare_review_audio` com `start_s` > 0) também sai com passos de 1.024 amostras."""
        for normalize, limiter in self.CASES:
            with self.subTest(normalize_loudness=normalize, limiter=limiter):
                render, index, priming = self._encode(normalize, limiter, 1.0)
                self.assertGreater(render.start_s, 0.0)
                self.assertGreater(render.duration_s, 3.0, "o salto do `loudnorm` precisa de mais de 3 s depois do cursor")
                self._assert_continuous_and_complete(render, index, priming)

    def _decoded_f32(self, source):
        """PCM f32le estéreo 48 kHz que o decoder de referência tira de um arquivo (caminho) ou de bytes de fMP4."""
        if isinstance(source, bytes):
            return subprocess.run([self.exe, "-v", "error", "-f", "mp4", "-i", "pipe:0", "-map", "0:a:0", "-ac", "2",
                                   "-ar", "48000", "-f", "f32le", "pipe:1"], input=source, capture_output=True,
                                  check=True, timeout=120).stdout
        return subprocess.run([self.exe, "-v", "error", "-i", str(source), "-map", "0:a:0", "-ac", "2", "-ar", "48000",
                               "-f", "f32le", "pipe:1"], capture_output=True, check=True, timeout=120).stdout

    def test_a8_the_new_persisted_audio_is_bit_for_bit_the_pcm_of_the_preview_made_by_the_same_chain(self):
        """A8: o PCM decodificado do áudio persistido é o da preview (AAC 128k) da mesma cadeia, amostra a amostra.

        O áudio persistido e a preview codificam o mesmo grafo de áudio com o mesmo encoder (AAC 128k), então o que o
        decoder devolve é igual bit a bit, do primeiro ao último sample da montagem. O fMP4 persistido guarda o pacote
        de priming de 1.024 amostras no começo (o `timestampOffset` do navegador o descarta) e o MP4 da preview o
        descarta pela lista de edição; por isso o alinhamento é de `priming` amostras. Antes da correção do `loudnorm`
        (montagem de 4,597 s) a preview, assim como a full, perdia as últimas amostras do áudio (144 a 384, conforme o
        limiter), e a contagem de amostras e a igualdade do final falhavam. A full usa AAC 192k, outro bitrate, então a
        referência bit a bit é a preview da mesma cadeia; o PCM do grafo antes do AAC já é igual ao da full em
        `ReviewPersistedAudioTests`.
        """
        from editor.render.preview import render_preview

        frame_bytes = 2 * 4  # estéreo, f32
        for normalize, limiter in ((True, True), (True, False)):
            with self.subTest(normalize_loudness=normalize, limiter=limiter):
                render, index, priming = self._encode(normalize, limiter, 0.0)
                persisted = self._decoded_f32((self.root / "audio.m4a").read_bytes()[:index.end])
                render_preview(self.root)
                preview = self._decoded_f32(self.root / "preview.mp4")
                samples = round(render.duration_s * 48000)
                self.assertEqual(len(preview) // frame_bytes, samples, "a preview não tem as amostras da montagem")
                self.assertEqual(persisted[priming * frame_bytes:(priming + samples) * frame_bytes], preview,
                                 "o áudio persistido não é o PCM da preview da mesma cadeia")

# --- Caixa de fundo na revisão (phase 20, A10) ---------------------------------------------------------


BOX_LAYER = {
    **TEXT_LAYER, "start_s": 0.5, "end_s": 3.5, "size_px": 14,
    "box": {"color": "#FF0000", "opacity": 0.6, "padding_px": 6},
}
"""Camada de texto da fonte sintética (160x90) com caixa translúcida, sombra e contorno, visível de 0,5 a 3,5 s."""

BOX_CAPTIONS = {
    "style": {"font": "Arial", "size_px": 12, "color": "#FFFFFF",
              "box": {"color": "#0000FF", "opacity": 0.8, "padding_px": 4}},
    "items": [{"source_id": "main", "in_s": 3.0, "out_s": 5.0, "text": "Legenda com caixa"}],
}
"""Legenda de 1,0 a 3,0 s na timeline (o segmento lê a fonte de 2 a 6 s) com caixa própria."""


class ReviewBoxEquivalenceTests(LiveStreamTestCase):
    """A10: a revisão ao vivo, o scrub e as janelas da revisão mostram a caixa da camada e da legenda como a full."""

    def box_document(self, workdir: Path) -> tuple[dict, dict]:
        """Instala as fontes e valida o plano de 4 s com a camada e a legenda com caixa."""

        self.install_sources(workdir)
        document = plan([segment(2, 6)], layers=[BOX_LAYER])
        document["captions"] = BOX_CAPTIONS
        return load(workdir, document)

    def test_a10_stream_scrub_and_review_windows_equal_the_full_with_boxes(self) -> None:
        """A10: de qualquer T (início, meio da camada e da legenda, perto do fim) e em janelas iniciadas no meio, o quadro é o da full."""

        with live_workdir() as workdir:
            document, validation = self.box_document(workdir)
            reference = [digest for _, _, digest in full_outputs(workdir, document, validation).frames]
            self.assertEqual(len(reference), 100)
            # A caixa precisa estar nos quadros da full: sem `box` na camada e na legenda os quadros mudam.
            plain = {**document, "layers": [{key: value for key, value in BOX_LAYER.items() if key != "box"}],
                     "captions": {**BOX_CAPTIONS, "style": {key: value for key, value in BOX_CAPTIONS["style"].items()
                                                            if key != "box"}}}
            plain_document, plain_validation = load(workdir, plain)
            plain_frames = [digest for _, _, digest in full_outputs(workdir, plain_document, plain_validation).frames]
            for index in (15, 40, 60, 80):  # 0,6 s (só a camada), 1,6 s e 2,4 s (camada e legenda), 3,2 s (só a camada)
                self.assertNotEqual(reference[index], plain_frames[index], f"o quadro {index} deve mostrar a caixa")
            document, validation = load(workdir, document)

            for start in (0, 0.64, 1.0, 2.2, 3.2):
                with self.subTest(parte="stream", t=start):
                    state, produced = live_outputs(workdir, document, validation, start)
                    first = round(start * state.frame_rate)
                    self.assertEqual([digest for _, _, digest in produced.frames], reference[first:])
                with self.subTest(parte="scrub", t=start):
                    scrub = live.prepare_live(workdir, document, validation, start, "full", audio=False)
                    tail = ["-map", f"[{scrub.graph.video_label}]", "-frames:v", "1", "-an", "-f", "framemd5", "-"]
                    with live.filter_script(workdir, scrub) as script:
                        result = subprocess.run(
                            [str(dependencies.resolve_executable("ffmpeg")), *live.live_arguments(scrub, script, tail)],
                            capture_output=True, check=True, timeout=120,
                        ).stdout.decode()
                    self.assertEqual([digest for _, _, digest in parse_framemd5(result)],
                                     [reference[round(start * scrub.frame_rate)]])
            for first, count in ((0, 100), (20, 30), (33, 30), (61, 39)):  # janelas que começam no meio da camada e da legenda
                with self.subTest(parte="janela", janela=(first, count)):
                    state = live.prepare_review_video(workdir, document, validation, first, count, "full")
                    self.assertEqual(window_digests(workdir, state), reference[first:first + count])


if __name__ == '__main__':
    unittest.main()
