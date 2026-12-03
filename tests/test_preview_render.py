"""Testes da composição FFmpeg, do contrato da preview e da publicação atômica."""

from __future__ import annotations

from array import array
from contextlib import contextmanager
import copy
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from collections.abc import Iterator
from unittest.mock import patch
from uuid import uuid4

from editor import dependencies, process
from editor.contracts import CliError
from editor.integrity.approval import approve_workdir
from editor.media import MediaMetadata, inspect_source
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import FfmpegGraph, _scaled_font_size, build_ffmpeg_graph
from editor.render.full import render_full
from editor.render.preview import render_preview
from tests.test_full_render import temporary_leftovers
from tests.support import remove_tree, require_fixtures, require_tools, without_frame_grid, without_position_retiming


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
WORKFLOW_PLAN = WORKFLOW_DIR / "plan.json"
WORKFLOW_SOURCES = WORKFLOW_DIR / "sources"
IMAGE_FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "phase-1" / "images"


def run_module(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Executa o ponto de entrada real para provar o envelope do render de preview."""

    return subprocess.run(
        [sys.executable, "-m", "editor", *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@contextmanager
def workspace_tempdir() -> Iterator[Path]:
    """Cria um trabalho isolado no workspace para não publicar artefatos no fixture versionado."""

    temporary_path = PROJECT_ROOT / f"tmp-preview-render-{uuid4().hex}"
    temporary_path.mkdir()
    try:
        yield temporary_path
    finally:
        remove_tree(temporary_path)


def copy_workflow(workdir: Path) -> None:
    """Copia plano e fontes locais para que cada teste tenha estado de trabalho independente."""

    shutil.copy2(WORKFLOW_PLAN, workdir / "plan.json")
    shutil.copytree(WORKFLOW_SOURCES, workdir / "sources")


def create_motion_source(workdir: Path) -> Path:
    """Cria no trabalho temporário uma fonte espacial para tornar o movimento observável por pixels."""

    output_path = workdir / "sources" / "motion.mp4"
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=25:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-an",
            "-movflags",
            "+faststart",
            "-y",
            str(output_path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return output_path


def create_layer_video_source(workdir: Path) -> Path:
    """Gera clipe quadrado vermelho/verde com áudio para provar recorte e descarte do som."""

    output_path = workdir / "sources" / "layer.mp4"
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=red:size=160x160:rate=25:duration=1",
            "-f", "lavfi", "-i", "color=c=green:size=160x160:rate=25:duration=1",
            "-f", "lavfi", "-i", "sine=frequency=1000:duration=2",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", "-y", str(output_path),
        ], capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return output_path


def use_video_only_motion_fixture(workdir: Path) -> None:
    """Troca a fonte-base pela fixture espacial e remove áudio para isolar a prova visual."""

    create_motion_source(workdir)
    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["sources"][0]["path"] = "sources/motion.mp4"
    for segment in document["segments"]:
        segment["audio"] = {"mode": "mute", "tracks": []}
    (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


def extract_rgb_frame(path: Path, timestamp: float) -> bytes:
    """Extrai um frame RGB real para comparar o enquadramento publicado pelo render."""

    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(timestamp),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def mean_frame_difference(first: bytes, second: bytes) -> float:
    """Calcula a diferença média de pixels sem depender de uma biblioteca de imagens."""

    if len(first) != len(second):
        raise AssertionError("frames com dimensões diferentes")
    return sum(abs(left - right) for left, right in zip(first, second)) / len(first)


def mean_region_difference(
    first: bytes, second: bytes, left: int, top: int, right: int, bottom: int
) -> float:
    """Mede a alteração real em uma região do canvas 320x180 para provar o recorte."""

    differences = (
        abs(first[(row * 320 + column) * 3 + channel] - second[(row * 320 + column) * 3 + channel])
        for row in range(top, bottom)
        for column in range(left, right)
        for channel in range(3)
    )
    return sum(differences) / ((right - left) * (bottom - top) * 3)


def extract_mono_samples(path: Path) -> list[int]:
    """Extrai PCM mono para medir a presença de áudio em janelas temporais reais."""

    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout:
        raise AssertionError(result.stderr.decode(errors="replace"))
    samples = array("h")
    samples.frombytes(result.stdout)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tolist()


def mean_audio_level(samples: list[int], start_s: float, end_s: float) -> float:
    """Calcula o nível médio absoluto de uma janela sem depender de bibliotecas de áudio."""

    start = int(start_s * 48_000)
    end = min(len(samples), int(end_s * 48_000))
    window = samples[start:end]
    if not window:
        return 0.0
    return sum(abs(sample) for sample in window) / len(window)


def configure_j_l_audio_plan(workdir: Path, *, with_cuts: bool) -> None:
    """Prepara planos comparáveis, mantendo áudio no primeiro grupo e isolando a fronteira L."""

    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["segments"][2]["audio"] = {"mode": "mute", "tracks": []}
    document["audio_processing"] = {
        "normalize_loudness": False,
        "target_lufs": -16,
        "limiter": {"enabled": False, "ceiling_dbfs": -1},
        "ducking": False,
    }
    if with_cuts:
        document["segments"][1]["audio"]["tracks"][0]["in_s"] = 0.5
        document["segments"][1]["audio"]["tracks"][0]["out_s"] = 1.4
        document["cuts"] = [
            {"after_segment": 1, "type": "j", "duration_s": 0.2},
            {"after_segment": 2, "type": "l", "duration_s": 0.2},
        ]
    else:
        document["cuts"] = []
    (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")


class PreviewRenderTests(unittest.TestCase):
    """Garante composição linear, áudio explícito e ausência de publicação parcial."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe locais para os cenários de integração da T8."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_PLAN, WORKFLOW_SOURCES)

    def test_real_cli_publishes_preview_with_profile_and_audio(self) -> None:
        """Confirma timeline, perfil 16:9, codecs aceitos, áudio e limpeza do temporário."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            source_hashes = {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (workdir / "sources").iterdir()
            }
            result = run_module(
                "render",
                "preview",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(payload["command"], "render preview")
            self.assertTrue(payload["ok"])
            data = payload["data"]
            preview_path = Path(data["artifact_path"])
            self.assertEqual(preview_path, workdir / "preview.mp4")
            self.assertTrue(preview_path.is_file())
            self.assertEqual(data["timeline_duration_seconds"], 2.0)
            self.assertEqual(data["cut_count"], 0)
            self.assertEqual(data["layer_count"], 1)
            self.assertEqual(data["profile"]["max_full_width"], 1920)
            self.assertEqual(data["profile"]["effective_full_width"], 320)
            self.assertNotIn("overlay_count", data)
            self.assertEqual(data["video"]["max_dimension"], 320)
            self.assertEqual(data["audio"], {"codec": "aac", "present": True})

            metadata = inspect_source(preview_path, require_audio=True, require_video=True)
            self.assertEqual((metadata.video_width, metadata.video_height), (320, 180))
            self.assertEqual(metadata.video_codec, "h264")
            self.assertEqual(metadata.audio_codec, "aac")
            self.assertAlmostEqual(metadata.duration_seconds, 2.0, places=1)
            self.assertEqual(
                {
                    path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (workdir / "sources").iterdir()
                },
                source_hashes,
            )
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_large_filter_graph_uses_file_and_keeps_process_arguments_short(self) -> None:
        """Confirma que um grafo grande chega ao processo somente pelo arquivo temporário."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            captured: dict[str, object] = {}
            original_builder = build_ffmpeg_graph
            original_run_tool = process.run_tool
            padding = " " * 100_001

            def fake_build_graph(
                document: dict[str, object],
                validation: dict[str, object],
                *,
                canvas_width: int,
                canvas_height: int,
                windows: bool = False,
                audio_gain_db: float | None = None,
            ) -> FfmpegGraph:
                """Amplia apenas o grafo de prova, preservando labels, fontes e janelas reais."""

                graph = original_builder(
                    document,
                    validation,
                    canvas_width=canvas_width,
                    canvas_height=canvas_height,
                    windows=windows,
                    audio_gain_db=audio_gain_db,
                )
                return FfmpegGraph(
                    filter_complex=graph.filter_complex + padding,
                    video_label=graph.video_label,
                    audio_label=graph.audio_label,
                    input_source_ids=graph.input_source_ids,
                    has_audio=graph.has_audio,
                    input_windows=graph.input_windows,
                )

            def fake_run_tool(
                tool: str,
                arguments: list[str],
                *,
                timeout_seconds: float,
            ) -> subprocess.CompletedProcess[str]:
                """Lê o script no ponto de execução e simula uma saída válida do FFmpeg."""

                # A medição do ganho de normalização (phase 15) também chama o FFmpeg pelo mesmo `process.run_tool`; só o
                # render da preview é simulado, e a medição roda de verdade (as duas passadas têm `-vn` ou `ebur128`).
                if tool != "ffmpeg" or "-encoders" in arguments or "-vn" in arguments or any(
                        "ebur128" in item for item in arguments):
                    return original_run_tool(
                        tool,
                        arguments,
                        timeout_seconds=timeout_seconds,
                    )
                script_option = "-/filter_complex"
                self.assertIn(script_option, arguments)
                self.assertNotIn("-filter_complex", arguments)
                script_path = Path(arguments[arguments.index(script_option) + 1])
                captured["arguments"] = list(arguments)
                captured["script"] = script_path.read_text(encoding="utf-8")
                shutil.copy2(WORKFLOW_DIR / "preview.mp4", Path(arguments[-1]))
                return subprocess.CompletedProcess(
                    args=[tool, *arguments],
                    returncode=0,
                    stdout="",
                    stderr="",
                )

            with (
                patch("editor.render.preview.build_ffmpeg_graph", side_effect=fake_build_graph),
                patch("editor.render.preview.process.run_tool", side_effect=fake_run_tool),
            ):
                result = render_preview(workdir)

            arguments = captured["arguments"]
            script = captured["script"]
            self.assertIsInstance(arguments, list)
            self.assertIsInstance(script, str)
            self.assertGreater(len(script), 100_000)
            executable = dependencies.resolve_executable("ffmpeg")
            assert executable is not None
            command_length = len(str(executable)) + 1 + sum(
                len(str(argument)) + 1 for argument in arguments
            )
            self.assertLess(command_length, 32_767)
            self.assertEqual(result["video"]["max_dimension"], 320)
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_render_exception_and_timeout_clean_all_operation_temporaries(self) -> None:
        """Confirma limpeza e preservação da preview em exceção operacional e timeout."""

        failures = (
            RuntimeError("simulated runner exception"),
            process.ProcessExecutionError("ffmpeg", timed_out=True),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with workspace_tempdir() as workdir:
                    copy_workflow(workdir)
                    previous_path = workdir / "preview.mp4"
                    previous = b"previous-preview"
                    previous_path.write_bytes(previous)
                    original_run_tool = process.run_tool

                    def fake_run_tool(
                        tool: str,
                        arguments: list[str],
                        *,
                        timeout_seconds: float,
                    ) -> subprocess.CompletedProcess[str]:
                        """Mantém sondagens reais e força a falha do processo de render."""

                        if tool == "ffmpeg" and "-encoders" not in arguments:
                            raise failure
                        return original_run_tool(
                            tool,
                            arguments,
                            timeout_seconds=timeout_seconds,
                        )

                    with patch("editor.render.preview.process.run_tool", side_effect=fake_run_tool):
                        with self.assertRaises((CliError, RuntimeError)):
                            render_preview(workdir)

                    self.assertEqual(previous_path.read_bytes(), previous)
                    self.assertEqual(temporary_leftovers(workdir), [])

    def test_text_layer_respects_box_interval_and_underlying_video(self) -> None:
        """Prova por frames que texto longo fica na caixa e só aparece no intervalo declarado."""

        with workspace_tempdir() as workdir:
            layered = workdir / "layered"
            baseline = workdir / "baseline"
            layered.mkdir()
            baseline.mkdir()
            for target in (layered, baseline):
                copy_workflow(target)
                use_video_only_motion_fixture(target)
            document = json.loads((layered / "plan.json").read_text(encoding="utf-8"))
            document["layers"] = [{
                "type": "text", "start_s": 0.5, "end_s": 1.25,
                "x": 0.1, "y": 0.2, "width": 0.25, "height": 0.2,
                "text": "MMMMMMMMMMMMMMMM\nSECOND-LINE", "font": "Arial",
                "size_px": 42, "color": "#FFFFFF", "align": "left", "wrap": False,
            }]
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            baseline_document = json.loads((baseline / "plan.json").read_text(encoding="utf-8"))
            baseline_document["layers"] = []
            (baseline / "plan.json").write_text(json.dumps(baseline_document), encoding="utf-8")

            layered_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            baseline_result = run_module("render", "preview", "--workdir", str(baseline.resolve()), "--json")
            self.assertEqual(layered_result.returncode, 0, layered_result.stderr)
            self.assertEqual(baseline_result.returncode, 0, baseline_result.stderr)
            self.assertEqual(json.loads(layered_result.stdout)["data"]["layer_count"], 1)

            active = extract_rgb_frame(layered / "preview.mp4", 0.75)
            plain = extract_rgb_frame(baseline / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(active, plain, 36, 40, 105, 66), 5)
            self.assertLess(mean_region_difference(active, plain, 125, 40, 200, 66), 2)
            self.assertLess(mean_region_difference(active, plain, 36, 85, 105, 110), 2)
            self.assertLess(mean_region_difference(active, plain, 240, 120, 300, 160), 2)
            for timestamp in (0.25, 1.5):
                self.assertLess(
                    mean_frame_difference(
                        extract_rgb_frame(layered / "preview.mp4", timestamp),
                        extract_rgb_frame(baseline / "preview.mp4", timestamp),
                    ),
                    2,
                )

            document["layers"][0].update({
                "text": "ONE TWO THREE FOUR FIVE SIX", "size_px": 24,
                "height": 0.4, "wrap": True, "align": "right",
            })
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            wrapped_document, wrapped_validation = load_validated_plan(layered)
            wrapped_graph = build_ffmpeg_graph(
                wrapped_document, wrapped_validation, canvas_width=320, canvas_height=180
            )
            self.assertIn("x=w-text_w", wrapped_graph.filter_complex)
            wrapped_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(wrapped_result.returncode, 0, wrapped_result.stderr)
            self.assertGreater(
                mean_region_difference(
                    extract_rgb_frame(layered / "preview.mp4", 0.75), plain,
                    36, 75, 105, 105,
                ),
                3,
            )
            document["layers"][0].update({
                "text": "A:B,C;[x]'\\z", "wrap": False, "align": "center",
            })
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            escaped_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(escaped_result.returncode, 0, escaped_result.stderr)

    def test_bold_text_uses_concrete_font_file_without_fontconfig_sidecar(self) -> None:
        """Confirma grafo e render real com o arquivo bold registrado, sem configuração lateral."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["layers"][0]["font"] = "Arial Bold"
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")

            validated_document, validation = load_validated_plan(workdir)
            graph = build_ffmpeg_graph(
                validated_document,
                validation,
                canvas_width=320,
                canvas_height=180,
            )
            resolved_font = validation["_resolved_font_files"]["Arial Bold"]
            self.assertIn("drawtext=fontfile=", graph.filter_complex)
            self.assertIn(Path(resolved_font).name.casefold(), graph.filter_complex.casefold())
            self.assertNotIn("fontconfig.xml", graph.filter_complex.casefold())

            result = run_module("render", "preview", "--workdir", str(workdir.resolve()), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(
                any(
                    path.name.casefold() == "fontconfig.xml"
                    for path in workdir.rglob("*")
                )
            )

    def test_image_layers_preserve_alpha_fit_interval_order_and_audio_contract(self) -> None:
        """Compara frames reais de contain, crop e z-order sem deixar imagem criar áudio."""

        with workspace_tempdir() as workdir:
            layered = workdir / "layered"
            baseline = workdir / "baseline"
            layered.mkdir()
            baseline.mkdir()
            for target in (layered, baseline):
                copy_workflow(target)
                use_video_only_motion_fixture(target)
            document = json.loads((layered / "plan.json").read_text(encoding="utf-8"))
            for source_id, name in (("alpha", "alpha.png"), ("blue", "blue.png")):
                shutil.copy2(IMAGE_FIXTURES / name, layered / "sources" / name)
                document["sources"].append({
                    "id": source_id, "kind": "image", "path": f"sources/{name}"
                })
            image_layer = {
                "type": "image", "start_s": 0.5, "end_s": 1.25,
                "x": 0.1, "y": 0.2, "width": 0.25, "height": 0.4,
                "source_id": "alpha", "fit": "contain",
            }
            document["layers"] = [image_layer]
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            baseline_document = json.loads((baseline / "plan.json").read_text(encoding="utf-8"))
            baseline_document["layers"] = []
            (baseline / "plan.json").write_text(json.dumps(baseline_document), encoding="utf-8")

            layered_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            baseline_result = run_module("render", "preview", "--workdir", str(baseline.resolve()), "--json")
            self.assertEqual(layered_result.returncode, 0, layered_result.stderr)
            self.assertEqual(baseline_result.returncode, 0, baseline_result.stderr)
            self.assertEqual(json.loads(layered_result.stdout)["data"]["audio"]["present"], False)
            active = extract_rgb_frame(layered / "preview.mp4", 0.75)
            plain = extract_rgb_frame(baseline / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(active, plain, 40, 58, 50, 65), 5)
            self.assertLess(mean_region_difference(active, plain, 75, 58, 85, 65), 2)
            for timestamp in (0.25, 1.5):
                self.assertLess(mean_frame_difference(
                    extract_rgb_frame(layered / "preview.mp4", timestamp),
                    extract_rgb_frame(baseline / "preview.mp4", timestamp),
                ), 2)

            image_layer["fit"] = "crop"
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            crop_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(crop_result.returncode, 0, crop_result.stderr)
            crop = extract_rgb_frame(layered / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(crop, active, 40, 58, 50, 65), 3)

            document["layers"].append({**image_layer, "source_id": "blue", "fit": "crop"})
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            stacked_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(stacked_result.returncode, 0, stacked_result.stderr)
            stacked = extract_rgb_frame(layered / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(stacked, crop, 40, 58, 50, 65), 5)

    def test_video_layer_preserves_base_timing_fit_order_and_explicit_audio(self) -> None:
        """Compara frames reais e confirma que o áudio da camada não chega à preview."""

        with workspace_tempdir() as workdir:
            layered = workdir / "layered"
            baseline = workdir / "baseline"
            layered.mkdir()
            baseline.mkdir()
            for target in (layered, baseline):
                copy_workflow(target)
                use_video_only_motion_fixture(target)
            create_layer_video_source(layered)
            document = json.loads((layered / "plan.json").read_text(encoding="utf-8"))
            document["sources"].append({"id": "layer", "kind": "video", "path": "sources/layer.mp4"})
            video_layer = {
                "type": "video", "start_s": 0.5, "end_s": 1.25,
                "x": 0.1, "y": 0.2, "width": 0.4, "height": 0.5,
                "source_id": "layer", "in_s": 0.75, "out_s": 1.5, "fit": "contain",
            }
            document["layers"] = [video_layer]
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            baseline_document = json.loads((baseline / "plan.json").read_text(encoding="utf-8"))
            baseline_document["layers"] = []
            (baseline / "plan.json").write_text(json.dumps(baseline_document), encoding="utf-8")

            layered_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            baseline_result = run_module("render", "preview", "--workdir", str(baseline.resolve()), "--json")
            self.assertEqual(layered_result.returncode, 0, layered_result.stdout + layered_result.stderr)
            self.assertEqual(baseline_result.returncode, 0, baseline_result.stdout + baseline_result.stderr)
            self.assertFalse(json.loads(layered_result.stdout)["data"]["audio"]["present"])
            active = extract_rgb_frame(layered / "preview.mp4", 0.75)
            plain = extract_rgb_frame(baseline / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(active, plain, 75, 75, 85, 85), 5)
            self.assertLess(mean_region_difference(active, plain, 35, 75, 45, 85), 2)
            self.assertGreater(mean_region_difference(
                extract_rgb_frame(layered / "preview.mp4", 0.6),
                extract_rgb_frame(layered / "preview.mp4", 1.0), 75, 75, 85, 85,
            ), 20)
            for timestamp in (0.25, 1.5):
                self.assertLess(mean_frame_difference(
                    extract_rgb_frame(layered / "preview.mp4", timestamp),
                    extract_rgb_frame(baseline / "preview.mp4", timestamp),
                ), 2)

            video_layer["fit"] = "crop"
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            crop_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(crop_result.returncode, 0, crop_result.stdout + crop_result.stderr)
            crop = extract_rgb_frame(layered / "preview.mp4", 0.75)
            self.assertGreater(mean_region_difference(crop, active, 35, 75, 45, 85), 5)

            shutil.copy2(IMAGE_FIXTURES / "blue.png", layered / "sources" / "blue.png")
            document["sources"].append({"id": "blue", "kind": "image", "path": "sources/blue.png"})
            document["layers"].append({
                "type": "image", "start_s": 0.5, "end_s": 1.25,
                "x": 0.1, "y": 0.2, "width": 0.4, "height": 0.5,
                "source_id": "blue", "fit": "crop",
            })
            (layered / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            stacked_result = run_module("render", "preview", "--workdir", str(layered.resolve()), "--json")
            self.assertEqual(stacked_result.returncode, 0, stacked_result.stdout + stacked_result.stderr)
            self.assertGreater(mean_region_difference(
                extract_rgb_frame(layered / "preview.mp4", 0.75), crop, 75, 75, 85, 85,
            ), 5)

    def test_graph_does_not_use_broll_audio_and_keeps_processing_explicit(self) -> None:
        """Confirma no grafo que B fornece somente imagem e o áudio controla a mixagem."""

        document, validation = load_validated_plan(WORKFLOW_DIR)
        graph = build_ffmpeg_graph(
            document,
            validation,
            canvas_width=320,
            canvas_height=180,
        )

        self.assertIn("[1:v:0]", graph.filter_complex)
        self.assertNotIn("[1:a:0]", graph.filter_complex)
        self.assertIn("[0:a:0]atrim=start=0.75:end=1.25", graph.filter_complex)
        self.assertIn("amix=inputs=2:duration=longest:dropout_transition=0:normalize=0", graph.filter_complex)
        # Phase 15 (D2): o alvo de normalização é um ganho estático (`volume`) antes do limiter, não mais o `loudnorm`.
        self.assertNotIn("loudnorm", graph.filter_complex)
        self.assertIn("alimiter=", graph.filter_complex)
        gained = build_ffmpeg_graph(
            document,
            validation,
            canvas_width=320,
            canvas_height=180,
            audio_gain_db=3.5,
        )
        self.assertIn("[aglobal]volume=3.5dB[anormalized];[anormalized]aresample=192000,alimiter=", gained.filter_complex)

    def test_real_cli_positions_j_and_l_audio_on_global_timeline(self) -> None:
        """Confirma por janelas reais a antecipação J, a extensão L e a mixagem sem ducking."""

        with workspace_tempdir() as workdir:
            cut_workdir = workdir / "cuts"
            static_workdir = workdir / "static"
            cut_workdir.mkdir()
            static_workdir.mkdir()
            copy_workflow(cut_workdir)
            copy_workflow(static_workdir)
            configure_j_l_audio_plan(cut_workdir, with_cuts=True)
            configure_j_l_audio_plan(static_workdir, with_cuts=False)

            cut_result = run_module(
                "render",
                "preview",
                "--workdir",
                str(cut_workdir.resolve()),
                "--json",
            )
            static_result = run_module(
                "render",
                "preview",
                "--workdir",
                str(static_workdir.resolve()),
                "--json",
            )
            cut_payload = json.loads(cut_result.stdout)
            static_payload = json.loads(static_result.stdout)

            self.assertEqual(cut_result.returncode, 0, cut_result.stderr)
            self.assertEqual(static_result.returncode, 0, static_result.stderr)
            self.assertEqual(cut_payload["data"]["cut_count"], 2)
            self.assertEqual(cut_payload["data"]["timeline_duration_seconds"], 2.0)
            self.assertTrue(cut_payload["data"]["audio"]["present"])
            self.assertAlmostEqual(
                inspect_source(
                    cut_workdir / "preview.mp4",
                    require_audio=True,
                    require_video=True,
                ).duration_seconds,
                2.0,
                places=1,
            )

            _, validation = load_validated_plan(cut_workdir)
            graph = build_ffmpeg_graph(
                json.loads((cut_workdir / "plan.json").read_text(encoding="utf-8")),
                validation,
                canvas_width=320,
                canvas_height=180,
            )
            self.assertIn("adelay=550|550", graph.filter_complex)
            self.assertIn(
                "amix=inputs=2:duration=longest:dropout_transition=0:normalize=0",
                graph.filter_complex,
            )
            self.assertIn("atrim=start=0:end=2", graph.filter_complex)
            self.assertNotIn("acrossfade", graph.filter_complex)
            self.assertNotIn("sidechaincompress", graph.filter_complex)

            cut_samples = extract_mono_samples(cut_workdir / "preview.mp4")
            static_samples = extract_mono_samples(static_workdir / "preview.mp4")
            cut_early = mean_audio_level(cut_samples, 0.60, 0.70)
            static_early = mean_audio_level(static_samples, 0.60, 0.70)
            cut_late = mean_audio_level(cut_samples, 1.30, 1.40)
            static_late = mean_audio_level(static_samples, 1.30, 1.40)

            self.assertGreater(cut_early, static_early * 1.4)
            self.assertGreater(cut_late, max(static_late * 4, 100))

    def test_real_cli_interpolates_motion_without_changing_canvas_or_duration(self) -> None:
        """Confirma por frames que o movimento altera o enquadramento sem remover o vídeo-base."""

        with workspace_tempdir() as workdir:
            motion_workdir = workdir / "motion"
            static_workdir = workdir / "static"
            motion_workdir.mkdir()
            static_workdir.mkdir()
            copy_workflow(motion_workdir)
            copy_workflow(static_workdir)
            use_video_only_motion_fixture(motion_workdir)
            use_video_only_motion_fixture(static_workdir)

            motion_plan = json.loads((motion_workdir / "plan.json").read_text(encoding="utf-8"))
            motion_plan["segments"][0]["video"]["motion"] = {
                "from": {"x": 0.25, "y": 0.5, "zoom": 1.0},
                "to": {"x": 0.75, "y": 0.5, "zoom": 2.0},
            }
            (motion_workdir / "plan.json").write_text(
                json.dumps(motion_plan),
                encoding="utf-8",
            )

            motion_result = run_module(
                "render",
                "preview",
                "--workdir",
                str(motion_workdir.resolve()),
                "--json",
            )
            static_result = run_module(
                "render",
                "preview",
                "--workdir",
                str(static_workdir.resolve()),
                "--json",
            )
            motion_payload = json.loads(motion_result.stdout)
            static_payload = json.loads(static_result.stdout)

            self.assertEqual(motion_result.returncode, 0, motion_result.stderr)
            self.assertEqual(static_result.returncode, 0, static_result.stderr)
            self.assertEqual(motion_payload["data"]["timeline_duration_seconds"], 2.0)
            self.assertEqual(motion_payload["data"]["video"]["width"], 320)
            self.assertEqual(motion_payload["data"]["video"]["height"], 180)
            self.assertGreater(
                mean_frame_difference(
                    extract_rgb_frame(motion_workdir / "preview.mp4", 0.4),
                    extract_rgb_frame(static_workdir / "preview.mp4", 0.4),
                ),
                5.0,
            )

    def test_real_cli_fills_zoom_out_with_black(self) -> None:
        """Confirma que o afastamento deixa áreas descobertas pretas no canvas fixo."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            use_video_only_motion_fixture(workdir)
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["segments"][0]["video"]["motion"] = {
                "from": {"x": 0.5, "y": 0.5, "zoom": 0.5},
                "to": {"x": 0.5, "y": 0.5, "zoom": 0.5},
            }
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            result = run_module(
                "render",
                "preview",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)
            frame = extract_rgb_frame(workdir / "preview.mp4", 0.3)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertGreater(
                sum(channel < 8 for channel in frame) / len(frame),
                0.5,
            )

    def test_source_cannot_alias_preview_destination(self) -> None:
        """Confirma que a preview vigente nunca pode ser usada como entrada do próprio render."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            render_preview(workdir)
            preview_path = workdir / "preview.mp4"
            previous_hash = hashlib.sha256(preview_path.read_bytes()).hexdigest()

            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document["sources"][0]["path"] = "preview.mp4"
            (workdir / "plan.json").write_text(
                json.dumps(document),
                encoding="utf-8",
            )

            with self.assertRaises(CliError) as raised:
                render_preview(workdir)

            self.assertEqual(raised.exception.code, "OUTPUT_INVALID")
            self.assertEqual(
                hashlib.sha256(preview_path.read_bytes()).hexdigest(),
                previous_hash,
            )
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_real_cli_publishes_video_only_preview_when_plan_mutes_audio(self) -> None:
        """Confirma que `mute` não cria uma faixa silenciosa publicada como áudio real."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            for segment in document["segments"]:
                segment["audio"] = {"mode": "mute", "tracks": []}
            (workdir / "plan.json").write_text(
                json.dumps(document),
                encoding="utf-8",
            )

            result = run_module(
                "render",
                "preview",
                "--workdir",
                str(workdir.resolve()),
                "--json",
            )
            payload = json.loads(result.stdout)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertFalse(payload["data"]["audio"]["present"])
            metadata = inspect_source(
                workdir / "preview.mp4",
                require_audio=False,
                require_video=True,
            )
            self.assertIsNone(metadata.audio_codec)

    def test_render_failure_preserves_previous_preview_and_cleans_temp(self) -> None:
        """Confirma que uma falha do FFmpeg não substitui a preview vigente nem deixa parcial."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            previous_path = workdir / "preview.mp4"
            previous = b"previous-preview"
            previous_path.write_bytes(previous)
            original_run_tool = process.run_tool

            def fake_run_tool(
                tool: str,
                arguments: list[str],
                *,
                timeout_seconds: float,
            ) -> subprocess.CompletedProcess[str]:
                """Mantém FFprobe real e simula falha somente na renderização."""

                if tool == "ffmpeg" and "-encoders" not in arguments:
                    return subprocess.CompletedProcess(
                        args=[tool, *arguments],
                        returncode=1,
                        stdout="",
                        stderr="simulated render failure",
                    )
                return original_run_tool(
                    tool,
                    arguments,
                    timeout_seconds=timeout_seconds,
                )

            with patch("editor.render.preview.process.run_tool", side_effect=fake_run_tool):
                with self.assertRaises(CliError) as raised:
                    render_preview(workdir)

            self.assertEqual(raised.exception.code, "RENDER_FAILED")
            self.assertEqual(previous_path.read_bytes(), previous)
            self.assertEqual(temporary_leftovers(workdir), [])
            self.assertFalse((workdir / "preview.mp4.tmp").exists())

    def test_invalid_rendered_metadata_preserves_preview_and_cleans_temp(self) -> None:
        """Rejeita codec, stream, dimensão ou duração incompatível sem publicar o staging."""

        valid = {
            "path": Path("render.mp4"),
            "container": "mp4",
            "audio_codec": "aac",
            "video_codec": "h264",
            "duration_seconds": 2.0,
            "size_bytes": 1,
            "sample_rate": 48_000,
            "channels": 2,
            "video_width": 320,
            "video_height": 180,
            "video_frame_rate": 25.0,
        }
        cases = {
            "codec_or_stream": CliError(
                code="MEDIA_UNSUPPORTED",
                message="metadado incompatível",
                exit_code=4,
            ),
            "dimension": MediaMetadata(**(valid | {"video_width": 640})),
            "duration": MediaMetadata(**(valid | {"duration_seconds": 3.0})),
            "audio_stream": MediaMetadata(**(valid | {"audio_codec": None})),
            # R7: a allowlist das fontes aceita HEVC e o MP4 renderizado só pode ser H.264/AAC.
            "video_codec_hevc": MediaMetadata(**(valid | {"video_codec": "hevc"})),
            "audio_codec_not_aac": MediaMetadata(**(valid | {"audio_codec": "mp3"})),
        }

        for name, inspection in cases.items():
            with self.subTest(name=name), workspace_tempdir() as workdir:
                copy_workflow(workdir)
                previous_path = workdir / "preview.mp4"
                previous = b"previous-preview"
                previous_path.write_bytes(previous)
                inspection_patch = (
                    patch(
                        "editor.render.preview.media.inspect_rendered_artifact",
                        side_effect=inspection,
                    )
                    if isinstance(inspection, CliError)
                    else patch(
                        "editor.render.preview.media.inspect_rendered_artifact",
                        return_value=inspection,
                    )
                )

                with patch("editor.render.preview._require_encoders"), patch(
                    "editor.render.preview._run_ffmpeg"
                ), inspection_patch:
                    with self.assertRaises(CliError) as raised:
                        render_preview(workdir)

                self.assertEqual(raised.exception.code, "RENDER_FAILED")
                if name in ("video_codec_hevc", "audio_codec_not_aac"):
                    # Os demais metadados são os válidos: a recusa vem só da conferência dos codecs.
                    self.assertEqual(
                        raised.exception.message,
                        "A preview renderizada não usa os codecs H.264 e AAC do contrato.",
                    )
                self.assertEqual(previous_path.read_bytes(), previous)
                self.assertEqual(temporary_leftovers(workdir), [])


# --- Escala do texto entre preview e full (T3 da phase 5, A6 e decisão 11) ----------------------

GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_1280 = (
    "58eecca65c6da5a2a8ed623a68b42920a42105b3c06e00f91fec81c2e2c088a1"
)
GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_320 = (
    "7bff34b21f98217774c73409b1f0d74f8f23b87b04d2cda45bf0b047a6460341"
)
"""`filter_complex` do plano do fixture `workflow` (texto "Paraty", `size_px` 32) em canvas 1280x720 e
320x180, registrados com o código anterior à T3: a full de planos existentes não pode mudar (decisão 11).

R5 (re-review final): os dois hashes foram regravados só porque o grafo ganhou `setsar=1` ao fim dos ramos
`crop`, `contain` e `preserve` (os valores anteriores eram 0d1f6b60... para 1280 e d548e988... para 320, e
o texto novo sem essa inserção devolve o antigo). Os pixels não mudaram: `framemd5` de vídeo e de áudio da
preview e da full da fixture `workflow` e de um plano 16:9 com texto são idênticos antes e depois (SAR já
1:1), o que cumpre a decisão 14.

10/10/2026: regravados porque a superfície de texto passou a ser um quadro único repetido por `loop` só no
intervalo visível (antes nascia em t = 0 e era desenhada quadro a quadro até o início da camada, o que
travava o stream ao vivo com dezenas de camadas; os valores anteriores eram 5c4645ae... para 1280 e
0141f15d... para 320). Prova no S04E36 (25 segmentos, 9 camadas sombreadas, 3.032 quadros crus em 1/2):
áudio idêntico, vídeo idêntico exceto 3 quadros de borda de camada, em que o grafo antigo perdia o
texto no primeiro quadro visível (início fora da grade de 25 fps) ou no último antes de `end`; o novo
os mostra, como manda o `enable`.

Phase 10 (passo 4, E10 e E11): regravados de b9472ff3... para 1280 e 96748c3e... para 320 porque o fixture
liga `loudnorm` e o limiter, e a cauda do grafo de áudio mudou: o `alimiter` ganhou a sobreamostragem a
192 kHz, a margem interna de 4 dB e o `asetpts=round(N/SR/TB)` (`ffmpeg_graph._audio_processing_filters`). Prova da
troca: o texto do grafo antigo e o do novo (full 1280, full 320 e preview 704x396) são iguais byte a byte até
`[anormalized];[anormalized]` e diferem só no fim,
`alimiter=limit=0.891251:level=0:latency=1[alimited]` contra
`aresample=192000,alimiter=limit=0.562341:level=0:latency=1,aresample=48000,asetpts=round(N/SR/TB)[alimited]`
(`limit` de -1 dBFS para -5 dBFS); a parte de vídeo, as camadas e o texto não mudaram. O efeito no áudio tem
prova própria (A3: pico real do MP4 igual ou abaixo do teto na full e na preview; A5: `tfdt` de 1.024 amostras em
`tests/test_full_render.py` e `tests/test_review_render.py`), e a guarda de que um plano sem `loudnorm` nem
limiter não muda é a de A7 (`tests/test_aspect_ratio.py`).

Phase 10 (passo 5a, E8): regravados de f1b97b29... para c21d5866... (1280) e de 4156c214... para e1a9377c...
(320) porque a superfície de texto ganhou uma cauda maior (`ffmpeg_graph.TEXT_SURFACE_TAIL_S`, de um quadro da
grade de 25 para três), para o texto cobrir o último quadro de saída com tempo menor que `end_s`. Prova da
troca: o texto do grafo antigo e o do novo (full 1280, full 320 e preview 704x396) são iguais byte a byte e
diferem numa só linha, a superfície da camada `textlayer0`, em que `trim=duration=0.79` virou
`trim=duration=0.87` (a camada vai de 0,5 s a 1,25 s); vídeo, áudio, fonte e posição não mudaram. O efeito nos
quadros tem prova própria em `tests/test_text_style.py` (A1, `TextHoldEndTests`: vermelha a 29,97 e a 30 fps
antes da correção, verde depois, com o primeiro quadro do texto inalterado e 25 fps preservado, na preview e
na full, camada e legenda). Neste fixture, de 25 quadros por segundo e fim da camada na grade, o `framemd5` de
vídeo e de áudio decodificados da preview e da full é idêntico com a cauda antiga e com a nova.

Phase 15 (passo 1, D2): regravados de c21d5866... para 58eecca6... (1280) e de e1a9377c... para 345ad174... (320)
porque a normalização deixou de ser o `loudnorm` dinâmico e passou a ser um ganho estático medido em malha fechada
(`render/loudness.py`), que entra como `volume` antes do limiter só quando o ganho é dado. O grafo deste teste não
recebe ganho (`audio_gain_db=None`), então o `volume` não aparece. Prova da troca: o texto do grafo anterior (commit
3e39888) e o novo, nos dois canvas, diferem só pela linha `[aglobal]loudnorm=I=-16:LRA=7:TP=-1:linear=false:
print_format=none[anormalized]` e pelo rótulo de entrada do limiter (`[anormalized]aresample=192000,...` virou
`[aglobal]aresample=192000,...`); vídeo, texto, camadas e a própria cadeia do limiter (`limit=0.562341`, sobreamostragem
e `asetpts`) não mudaram. A preservação do que não normaliza tem prova própria em `tests/test_loudness.py` (A10 e A12:
hashes da 2.6.0 para plano sem normalização nem limiter e para só limiter).

2.17.0: o de 320 foi regravado de 345ad174... porque a quebra do texto passou a usar a largura real dos glifos
(`render/glyphs.py`). Em 320 px "Paraty" não cabe numa linha com nenhuma das duas regras: a largura média de 0,6 em
partia em "Par" e "aty", a medida real parte em "Para" e "ty", no último caractere que cabe. Essa é a única diferença
do texto (os dois grafos comparados sem o `asetpts` da 2.16.1). O de 1280 não muda: lá o texto cabe numa linha."""

TEXT_SAMPLE_SECONDS = 0.7
"""Instante com o texto visível (as camadas dos planos desta seção vão de 0,2 s a 1,3 s)."""

TEXT_FRACTION_TOLERANCE = 0.02
"""Tolerância da spec (A6): 2% da largura do quadro entre a fração medida na preview e na full."""


def create_black_wide_source(path: Path) -> None:
    """Gera uma fonte 1280x720 preta, sem áudio, para que só o texto branco apareça no quadro."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=1280x720:r=25:d=1.5",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def with_full_width(validation: dict[str, object], full_width: int) -> dict[str, object]:
    """Cópia da validação com `profile.full_width` trocado, para montar o grafo de um canvas conhecido.

    O grafo lê dali a largura em que o `size_px` do texto é definido; a validação do fixture
    traz 320 (largura da fonte) e as provas de grafo precisam de 1280 ou 1080.
    """

    adjusted = copy.deepcopy(validation)
    adjusted["profile"]["full_width"] = full_width
    return adjusted


def text_scale_plan(aspect_ratio: str, fit: str, text: str, size_px: int) -> dict[str, object]:
    """Plano de um segmento mudo com uma camada de texto branco alinhada à esquerda sobre fundo preto."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": aspect_ratio},
        "sources": [{"id": "wide", "kind": "video", "path": "sources/wide.mp4"}],
        "segments": [{
            "video": {"source_id": "wide", "in_s": 0, "out_s": 1.5, "fit": fit},
            "audio": {"mode": "mute", "tracks": []},
        }],
        "cuts": [],
        "layers": [{
            "type": "text", "start_s": 0.2, "end_s": 1.3,
            "x": 0.05, "y": 0.4, "width": 0.9, "height": 0.3,
            "text": text, "font": "Arial", "size_px": size_px,
            "color": "#FFFFFF", "align": "left", "wrap": True,
        }],
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def measure_text_extent(path: Path, width: int, height: int) -> tuple[float, float, int]:
    """Mede o texto branco do quadro: fração da largura do início, da extensão e o número de linhas.

    Decodifica um quadro em tons de cinza e marca como texto o pixel acima de 128 (o fundo é preto).
    Uma linha de texto é uma faixa contínua de linhas de pixels com texto, separada das demais por
    linhas vazias; por isso o texto de prova usa só maiúsculas, que não têm descendentes.
    """

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(TEXT_SAMPLE_SECONDS),
            "-i", str(path), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
        ],
        capture_output=True,
        check=True,
    )
    frame = result.stdout
    if len(frame) != width * height:
        raise AssertionError(f"quadro de {path.name} com tamanho inesperado")
    bright_only = bytes(1 if value > 128 else 0 for value in range(256))
    first_x, last_x, lines, in_line = width, -1, 0, False
    for row_index in range(height):
        row = frame[row_index * width:(row_index + 1) * width].translate(bright_only)
        first = row.find(b"\x01")
        if first < 0:
            in_line = False
            continue
        if not in_line:
            lines += 1
            in_line = True
        first_x = min(first_x, first)
        last_x = max(last_x, row.rfind(b"\x01"))
    if last_x < 0:
        raise AssertionError(f"nenhum texto encontrado em {path.name}")
    return first_x / width, (last_x - first_x + 1) / width, lines


class TextScaleTests(unittest.TestCase):
    """O `size_px` do texto é definido na full: a preview o escala e a full permanece intacta."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe locais e o fixture do workflow, usado nas provas de grafo."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_PLAN, WORKFLOW_SOURCES)

    def render_pair(self, workdir: Path, plan: dict[str, object]) -> tuple[dict, dict]:
        """Renderiza preview, aprova e renderiza a full do plano, devolvendo os dois `data`."""

        (workdir / "sources").mkdir(parents=True)
        create_black_wide_source(workdir / "sources" / "wide.mp4")
        (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        preview = render_preview(workdir)
        approve_workdir(workdir)
        return preview, render_full(workdir)

    def test_text_occupies_the_same_fraction_of_the_frame_in_preview_and_full(self) -> None:
        """A6: texto medido nos frames da preview e da full ocupa a mesma fração da largura, em 16:9 e 9:16."""

        cases = {
            # 16:9: preview 704x396 contra full 1280x720, uma linha.
            "16:9": ("preserve", "MERCADO HAN", 80, (704, 396), (1_280, 720), 1),
            # 9:16 com fonte horizontal em `crop`: preview 404x720 contra full 1080x1920, duas linhas.
            "9:16": ("crop", "MERCADO HAN DANANG BEACH PARK", 72, (404, 720), (1_080, 1_920), 2),
        }
        for aspect_ratio, (fit, text, size_px, preview_size, full_size, lines) in cases.items():
            with self.subTest(aspect_ratio=aspect_ratio), workspace_tempdir() as root:
                preview, full = self.render_pair(
                    root / "work", text_scale_plan(aspect_ratio, fit, text, size_px)
                )
                self.assertEqual((preview["video"]["width"], preview["video"]["height"]), preview_size)
                self.assertEqual((full["video"]["width"], full["video"]["height"]), full_size)

                preview_left, preview_width, preview_lines = measure_text_extent(
                    root / "work" / "preview.mp4", *preview_size
                )
                full_left, full_width, full_lines = measure_text_extent(
                    root / "work" / "full.mp4", *full_size
                )
                self.assertGreater(full_width, 0.2, "o texto de prova deve ocupar boa parte do quadro")
                self.assertAlmostEqual(preview_width, full_width, delta=TEXT_FRACTION_TOLERANCE)
                self.assertAlmostEqual(preview_left, full_left, delta=TEXT_FRACTION_TOLERANCE)
                self.assertEqual((preview_lines, full_lines), (lines, lines))

    def test_full_graph_with_text_is_unchanged_and_preview_scales_the_font(self) -> None:
        """A full mantém o `size_px` e o grafo de antes; a preview usa o corpo escalado pela largura da full."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document, native_validation = load_validated_plan(workdir)
            # Full do fixture na resolução da própria fonte (320x180, `full_width` 320) e numa
            # full de 1280 de largura: canvas igual a `full_width`, então o fator é 1.
            for full_width, canvas_height, golden in (
                (320, 180, GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_320),
                (1_280, 720, GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_1280),
            ):
                with self.subTest(full_width=full_width):
                    full_graph = build_ffmpeg_graph(
                        document,
                        with_full_width(native_validation, full_width),
                        canvas_width=full_width,
                        canvas_height=canvas_height,
                    )
                    # Sem o timestamp refeito no posicionamento do áudio da 2.16.1 (`without_position_retiming`) e sem a grade
                    # de quadros do plano da 2.25.0 (`without_frame_grid`).
                    self.assertEqual(
                        hashlib.sha256(without_position_retiming(without_frame_grid(full_graph.filter_complex)).encode("utf-8")).hexdigest(),
                        golden,
                    )
                    self.assertIn("fontsize=32:", full_graph.filter_complex)

            preview_graph = build_ffmpeg_graph(
                document,
                with_full_width(native_validation, 1_280),
                canvas_width=704,
                canvas_height=396,
            )
            self.assertIn("fontsize=18:", preview_graph.filter_complex)  # 32 x 704 / 1280 = 17,6
            self.assertNotIn("fontsize=32:", preview_graph.filter_complex)

    def test_wrap_breaks_at_the_same_points_in_preview_and_full(self) -> None:
        """A quebra de linha usa o `size_px` e a caixa da full, então a preview quebra onde a full quebra."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document, validation = load_validated_plan(workdir)
            document = copy.deepcopy(document)
            document["layers"][0].update({
                "text": "ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE", "size_px": 24,
                "x": 0.1, "width": 0.25, "wrap": True,
            })

            def drawn_text(canvas: tuple[int, int], full_width: int) -> str:
                graph = build_ffmpeg_graph(
                    document, with_full_width(validation, full_width),
                    canvas_width=canvas[0], canvas_height=canvas[1],
                )
                match = re.search(r"text='(.*?)':expansion=none", graph.filter_complex, re.DOTALL)
                self.assertIsNotNone(match)
                return match.group(1)

            full_text = drawn_text((1_280, 720), 1_280)
            self.assertGreaterEqual(full_text.count("\n"), 2, "a full deve quebrar o texto de prova")
            self.assertEqual(drawn_text((704, 396), 1_280), full_text)
            self.assertEqual(drawn_text((404, 720), 1_080), drawn_text((1_080, 1_920), 1_080))

    def test_scaled_font_size_rounds_half_up_keeps_full_exact_and_has_minimum_one(self) -> None:
        """Regra da decisão 11: `size_px × canvas / full` arredondado, mínimo 1 e fator 1 sem alteração."""

        self.assertEqual(_scaled_font_size(100, 404, 1_080), 37)  # 37,4
        self.assertEqual(_scaled_font_size(32, 704, 1_280), 18)  # 17,6
        self.assertEqual(_scaled_font_size(5, 1, 2), 3)  # 2,5 arredonda para cima
        self.assertEqual(_scaled_font_size(1, 404, 1_080), 1)  # 0,37 sobe ao mínimo
        for size_px in range(1, 513):
            self.assertEqual(_scaled_font_size(size_px, 1_080, 1_080), size_px)
            self.assertEqual(_scaled_font_size(size_px, 1_280, 1_280), size_px)


if __name__ == "__main__":
    unittest.main()
