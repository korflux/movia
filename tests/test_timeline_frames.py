"""Testes de `extract frames --timeline`: quadros compostos da montagem sem exportar `preview.mp4`.

A prova central é que o PNG publicado num instante T é, pixel a pixel (RGB de 8 bits), o quadro da full no mesmo
instante, com camada de texto, sombra e contorno: é o que permite à auditoria da skill dispensar a preview. Depois
vêm o manifesto (`source.kind` "timeline", plano e `plan_sha256`), o `source_id` padrão por plano, e as recusas na
borda sem nada publicado (instante fora da montagem, `--plan` sem `--timeline`, `--input` com `--timeline`, plano
inválido).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
import unittest
from uuid import uuid4

from editor import dependencies
from editor.render import live
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from editor.render.preview import _number
from tests.test_decode_windows import graph_arguments
from tests.support import remove_tree
from tests.test_live_stream import SCENARIOS, LiveStreamTestCase, live_workdir, load, run_ffmpeg


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_PLAN, TEXT_INSTANTS = SCENARIOS["texto"]


def run_module(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Executa o ponto de entrada real, como o agente faz, e devolve o envelope no stdout."""

    return subprocess.run([sys.executable, "-m", "editor", *arguments], cwd=PROJECT_ROOT, capture_output=True,
                          text=True, encoding="utf-8", check=False)


def full_rgb_frames(workdir: Path, document: dict[str, Any], validation: dict[str, Any]) -> tuple[list[bytes], int, int]:
    """Quadros da full em RGB de 8 bits cru, pelo grafo da full (canvas inteiro, janelas de decode), sem o núcleo ao vivo."""

    width, height = int(validation["profile"]["full_width"]), int(validation["profile"]["full_height"])
    graph = build_ffmpeg_graph(document, validation, canvas_width=width, canvas_height=height, windows=True)
    filter_option = dependencies.ffmpeg_filter_option()
    command = graph_arguments(graph, validation)
    inputs = command[: command.index(filter_option)]
    script = workdir / f"filter-{uuid4().hex}.txt"
    script.write_bytes(graph.filter_complex.encode("utf-8"))
    raw = workdir / f"{uuid4().hex}.rgb"
    outputs = ["-map", f"[{graph.video_label}]", "-r", _number(live.output_frame_rate(document, validation)),
               "-pix_fmt", "rgb24", "-f", "rawvideo", str(raw)]
    if graph.audio_label:  # toda saída do grafo precisa de destino
        outputs += ["-map", f"[{graph.audio_label}]", "-f", "null", "-"]
    run_ffmpeg([*inputs, filter_option, str(script), *outputs])
    data, size = raw.read_bytes(), width * height * 3
    return [data[index : index + size] for index in range(0, len(data), size)], width, height


def png_rgb(path: Path) -> bytes:
    """Pixels RGB de 8 bits crus do PNG publicado."""

    return run_ffmpeg(["-hide_banner", "-loglevel", "error", "-i", str(path), "-pix_fmt", "rgb24", "-f", "rawvideo", "-"])


class TimelineFramesTests(LiveStreamTestCase):
    """A montagem vira quadros de auditoria iguais aos da full, publicados como os de `extract frames --input`."""

    def test_timeline_frames_equal_the_full_pixel_by_pixel_and_publish_the_manifest(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, TEXT_PLAN)
            reference, width, height = full_rgb_frames(workdir, document, validation)
            stamps = ",".join(str(value) for value in TEXT_INSTANTS)
            result = run_module("extract", "frames", "--workdir", str(workdir), "--timeline",
                                "--timestamps", stamps, "--json")
            self.assertEqual(result.returncode, 0, result.stdout)
            envelope = json.loads(result.stdout)
            self.assertEqual(envelope["command"], "extract frames")
            data = envelope["data"]
            self.assertEqual((data["source_id"], data["kind"], data["plan"]), ("timeline", "timeline", "plan.json"))
            self.assertEqual(data["plan_sha256"], validation["plan_sha256"])
            self.assertEqual(data["frame_count"], len(TEXT_INSTANTS))
            manifest = json.loads((workdir / "frames" / "timeline" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["source"], {
                "duration_seconds": round(float(validation["timeline"]["duration_seconds"]), 6), "id": "timeline",
                "kind": "timeline", "plan": "plan.json", "plan_sha256": validation["plan_sha256"],
            })
            rate = live.output_frame_rate(document, validation)
            for frame, requested in zip(manifest["frames"], TEXT_INSTANTS, strict=True):
                with self.subTest(t=requested):
                    path = workdir / frame["path"]
                    self.assertEqual(path.read_bytes()[: len(PNG_SIGNATURE)], PNG_SIGNATURE)
                    self.assertEqual(frame["timestamp_requested_s"], requested)
                    index = round(frame["timestamp_effective_s"] * rate)
                    produced = png_rgb(path)
                    self.assertEqual(len(produced), width * height * 3)
                    if produced != reference[index]:
                        # Diagnóstico da divergência: quantos bytes, o delta máximo e a fonte resolvida.
                        deltas = [abs(a - b) for a, b in zip(produced, reference[index]) if a != b]
                        self.fail(f"o quadro {index} difere do da full: {len(deltas)} bytes, delta máximo {max(deltas)}, "
                                  f"fonte {validation.get('_resolved_font_files')}")
            self.assertFalse((workdir / "preview.mp4").exists(), "a extração não exporta preview")
            self.assertEqual([item.name for item in (workdir / ".tmp").iterdir()], [], "sem temporário deixado")

    def test_batched_frames_equal_the_single_frame_path_in_every_scenario_out_of_order_and_repeated(self) -> None:
        """2.18.0: `extract_timeline_pngs` (grupos num FFmpeg só) dá, instante a instante, o PNG de `extract_timeline_png`,
        com a ordem pedida, instantes repetidos e grupos separados por mais de `TIMELINE_BATCH_SPAN_S`."""

        for name, (plan, instants) in SCENARIOS.items():
            with self.subTest(cenario=name), live_workdir() as workdir:
                self.install_sources(workdir)
                document, validation = load(workdir, plan)
                requested = [*reversed(instants), instants[0]]
                batched = live.extract_timeline_pngs(workdir, document, validation, requested)
                self.assertEqual(len(batched), len(requested))
                for start, (effective, image) in zip(requested, batched, strict=True):
                    single_effective, single = live.extract_timeline_png(workdir, document, validation, start)
                    self.assertEqual(effective, single_effective)
                    self.assertEqual(self.pixels(image), self.pixels(single), (name, start))

    def pixels(self, png: bytes) -> bytes:
        """Pixels RGB crus de um PNG em memória (o PNG em si pode diferir só nos metadados do encoder)."""

        return subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "png_pipe", "-i", "pipe:0",
                               "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], input=png, capture_output=True,
                              check=True).stdout

    def test_png_stream_is_split_by_chunks_and_a_truncated_tail_is_dropped(self) -> None:
        """`_split_png_stream` separa pelos chunks até o `IEND` e não devolve um PNG cortado."""

        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, TEXT_PLAN)
            _, first = live.extract_timeline_png(workdir, document, validation, 0.0)
            _, second = live.extract_timeline_png(workdir, document, validation, 1.0)
        self.assertEqual(live._split_png_stream(first + second), [first, second])
        self.assertEqual(live._split_png_stream(first + second[:-5]), [first])
        self.assertEqual(live._split_png_stream(b"lixo" + first), [])

    def test_plan_frames_default_to_their_own_folder_and_shortcut_is_equivalent(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            load(workdir, TEXT_PLAN)
            (workdir / "plans" / "curto").mkdir(parents=True)
            (workdir / "plans" / "curto" / "plan.json").write_text(json.dumps(TEXT_PLAN), encoding="utf-8")
            result = run_module("frames", "--workdir", str(workdir), "--timeline", "--plan", "curto",
                                "--timestamps", "1.0", "--json")
            self.assertEqual(result.returncode, 0, result.stdout)
            data = json.loads(result.stdout)["data"]
            self.assertEqual((data["source_id"], data["plan"]), ("timeline-curto", "plans/curto/plan.json"))
            self.assertTrue((workdir / "frames" / "timeline-curto" / "frame-0001.png").is_file())
            self.assertFalse((workdir / "frames" / "timeline").exists(), "o plano extra não escreve nos quadros da raiz")

    def test_invalid_requests_are_refused_without_publishing(self) -> None:
        with live_workdir() as workdir:
            self.install_sources(workdir)
            _, validation = load(workdir, TEXT_PLAN)
            duration = str(validation["timeline"]["duration_seconds"])
            cases = {
                "fora_da_montagem": (["--timeline", "--timestamps", duration], "MEDIA_LIMIT_EXCEEDED"),
                "plan_sem_timeline": (["--input", str(workdir / "sources" / "main.mp4"), "--plan", "x",
                                       "--timestamps", "1"], "ARGUMENT_INVALID"),
            }
            for name, (arguments, code) in cases.items():
                with self.subTest(caso=name):
                    result = run_module("extract", "frames", "--workdir", str(workdir), *arguments, "--json")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(json.loads(result.stdout)["error"]["code"], code)
            both = run_module("extract", "frames", "--workdir", str(workdir), "--timeline",
                              "--input", str(workdir / "sources" / "main.mp4"), "--timestamps", "1", "--json")
            self.assertEqual(both.returncode, 2, "argparse recusa as duas origens juntas")
            (workdir / "plan.json").write_text(json.dumps({**TEXT_PLAN, "segments": []}), encoding="utf-8")
            invalid = run_module("extract", "frames", "--workdir", str(workdir), "--timeline", "--timestamps", "1", "--json")
            self.assertEqual(json.loads(invalid.stdout)["error"]["code"], "PLAN_INVALID")
            self.assertFalse((workdir / "frames").exists(), "nenhuma recusa publica quadros")
            self.assertEqual([item.name for item in (workdir / ".tmp").iterdir()], [])


def lavfi_source(path: Path, source: str, timescale: int | None = None) -> None:
    """Vídeo H.264 sem áudio a partir de uma fonte `lavfi`, para os planos sintéticos de taxa mista.

    `timescale` grava a trilha com essa base de tempo (`-video_track_timescale`): a base em microssegundos reproduz o
    relógio da montagem do S04E52, em que a camada a 1/30000 ficava meio tique depois do quadro dela.
    """

    scale = ["-video_track_timescale", str(timescale)] if timescale else []
    run_ffmpeg(["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source, "-c:v", "libx264", "-g", "15",
                "-pix_fmt", "yuv420p", *scale, "-y", str(path)])


def mixed_plan(segments: int = 2) -> dict[str, Any]:
    """Montagem a 29,97 qps: `base` de 3 s, `rapido` (50 qps) de 3 s e, com `segments` > 2, mais `base` até cobrir o
    pedido; camada `quadro` (vermelho, 29,97 qps) no quarto superior esquerdo de 0,5 a 2,5 s."""

    items = [{"video": {"source_id": "base", "in_s": 0, "out_s": 3, "fit": "preserve"}, "audio": {"mode": "mute", "tracks": []}},
             {"video": {"source_id": "rapido", "in_s": 0, "out_s": 3, "fit": "preserve"}, "audio": {"mode": "mute", "tracks": []}}]
    items += [{"video": {"source_id": "base", "in_s": 0, "out_s": 3, "fit": "preserve"}, "audio": {"mode": "mute", "tracks": []}}
              for _ in range(segments - 2)]
    return {
        "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": "base", "kind": "video", "path": "sources/base.mp4"},
                    {"id": "rapido", "kind": "video", "path": "sources/rapido.mp4"},
                    {"id": "quadro", "kind": "video", "path": "sources/quadro.mp4"}],
        "segments": items, "cuts": [],
        "layers": [{"type": "video", "start_s": 0.5, "end_s": 2.5, "x": 0, "y": 0, "width": 0.5, "height": 0.5,
                    "source_id": "quadro", "in_s": 0, "out_s": 2, "fit": "crop"}],
        "audio_processing": {"normalize_loudness": False},
    }


def long_layer_plan() -> dict[str, Any]:
    """Montagem de 175 s da fonte `longa` (29,97 qps) com a camada `quadro` (vermelho) de 168 a 172 s no quarto superior
    esquerdo: o caso do S04E52, em que o erro da taxa de 6 casas já passa de meio microssegundo."""

    return {
        "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": "longa", "kind": "video", "path": "sources/longa.mp4"},
                    {"id": "quadro", "kind": "video", "path": "sources/quadro.mp4"}],
        "segments": [{"video": {"source_id": "longa", "in_s": 0, "out_s": 175, "fit": "preserve"},
                      "audio": {"mode": "mute", "tracks": []}}],
        "cuts": [],
        "layers": [{"type": "video", "start_s": 168, "end_s": 172, "x": 0, "y": 0, "width": 0.5, "height": 0.5,
                    "source_id": "quadro", "in_s": 0, "out_s": 4, "fit": "crop"}],
        "audio_processing": {"normalize_loudness": False},
    }


class TimelineFrameWindowTests(unittest.TestCase):
    """Quadro do scrub e do lote em plano com taxa mista (2026-11-29, S04E52): janela limitada, camada já aberta no
    primeiro quadro e lote igual ao quadro único quando o trecho cruza uma fonte de outra taxa."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cache = PROJECT_ROOT / f"tmp-frame-window-{uuid4().hex}"
        cls.cache.mkdir()
        lavfi_source(cls.cache / "base.mp4", "testsrc2=size=320x180:rate=30000/1001:duration=4", timescale=1_000_000)
        lavfi_source(cls.cache / "rapido.mp4", "testsrc=size=320x180:rate=50:duration=4")
        lavfi_source(cls.cache / "quadro.mp4", "color=c=red:size=320x180:rate=30000/1001:duration=5")
        lavfi_source(cls.cache / "longa.mp4", "testsrc2=size=320x180:rate=30000/1001:duration=180")

    @classmethod
    def tearDownClass(cls) -> None:
        remove_tree(cls.cache)

    def workdir(self, segments: int = 2):
        """Trabalho com as três fontes e o plano misto validado."""
        context = live_workdir()
        workdir = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        for name in ("base.mp4", "rapido.mp4", "quadro.mp4", "longa.mp4"):
            shutil.copy2(self.cache / name, workdir / "sources" / name)
        document = mixed_plan(segments) if segments else long_layer_plan()
        return (workdir, *load(workdir, document))

    def test_a_layer_already_open_at_t_is_in_the_first_frame(self) -> None:
        """T dentro da camada: o quadro traz o vermelho da camada no canto.

        Antes o primeiro quadro do grafo aberto em T saía sem ela. O `concat` põe a montagem em microssegundos e o quadro k
        da grade de 29,97 cai em k x 33.366,67 µs. A taxa da saída é a gravada com 6 casas (29,97003), que puxa T para
        baixo um pouco mais a cada quadro: depois de uns 170 s, nos quadros de resto 1 na divisão por 3, a montagem
        arredonda para baixo e a camada, posicionada em 1/30000, ficava mais de meio microssegundo depois dela, e o
        `overlay` não a aplicava (S04E52, 449 s, quadro 13.456). Os instantes abaixo são quadros com esse caso.
        """

        workdir, document, validation = self.workdir(segments=0)
        rate = live.output_frame_rate(document, validation)
        for start in (5071 / rate, 5080 / rate, 5089 / rate):
            with self.subTest(t=start):
                _, png = live.extract_timeline_png(workdir, document, validation, start)
                rgb = TimelineFramesTests.pixels(None, png)
                width = int(validation["profile"]["full_width"])
                red, green, blue = rgb[(10 * width + 10) * 3: (10 * width + 10) * 3 + 3]
                self.assertTrue(red > 200 and green < 60 and blue < 60, f"sem a camada em {start}: {(red, green, blue)}")

    def test_a_batch_that_crosses_a_source_of_another_rate_equals_the_single_frames(self) -> None:
        """Lote com um instante no trecho de 50 qps: cada PNG é o do quadro único (antes, o índice do `select` escorregava)."""

        workdir, document, validation = self.workdir()
        requested = [1.0, 4.0, 5.5]
        batched = live.extract_timeline_pngs(workdir, document, validation, requested)
        for start, (effective, image) in zip(requested, batched, strict=True):
            single_effective, single = live.extract_timeline_png(workdir, document, validation, start)
            self.assertEqual(effective, single_effective)
            self.assertEqual(TimelineFramesTests.pixels(None, image), TimelineFramesTests.pixels(None, single), start)

    def test_the_frame_graph_only_holds_what_crosses_the_requested_frames(self) -> None:
        """`prepare_live(frames=1)` em plano de 20 segmentos: o grafo termina logo depois de T e não abre os segmentos
        distantes; sem `frames`, ia até o fim do plano (um quadro do S04E52 levava de 30 a 83 s)."""

        workdir, document, validation = self.workdir(segments=20)
        bounded = live.prepare_live(workdir, document, validation, 1.0, "full", audio=False, frames=1)
        whole = live.prepare_live(workdir, document, validation, 1.0, "full", audio=False)
        rate = live.output_frame_rate(document, validation)
        self.assertLessEqual(bounded.duration_s, (1 + live.FRAME_WINDOW_SLACK) / rate + 1e-6)
        self.assertGreater(whole.duration_s, 50)
        # O `concat` dos segmentos diz quantos entraram no grafo (`n=`): só os que cruzam a janela, contra os 20 do plano.
        concat = re.compile(r"concat=n=(\d+):v=1")
        self.assertLessEqual(int(concat.search(bounded.graph.filter_complex).group(1)), 2)
        self.assertGreaterEqual(int(concat.search(whole.graph.filter_complex).group(1)), 19)
