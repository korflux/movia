"""Phase 13, passo 2: letterbox 2.39:1, grão estático e vinheta no grafo da preview e da full.

Cobre:

1. A1 (sem os campos o grafo é o anterior): nenhum filtro de acabamento no texto do grafo; a identidade
   byte a byte com a 2.4.0 fica nos `GOLDEN_*` de `test_aspect_ratio` e `test_text_style`, que rodam na
   mesma prova.
2. A2 (faixas por pixel, preview e full) e a conta da faixa em várias resoluções, inclusive as frações
   da revisão (`2*round((ih-iw*100/239)/4)`: par, igual em cima e embaixo, a 0,1281 do canvas).
3. A4 e A5 (a faixa fica por baixo): a legenda de caixa padrão cabe na área visível e o texto de camada
   aparece por cima da faixa.
4. A7 (grão estático: o mesmo padrão em quadros diferentes e em duas execuções) e A8 (cantos mais
   escuros que o centro com a vinheta, e a vinheta 0 não altera o grafo).

As fontes são geradas aqui por `ffmpeg -f lavfi`, numa pasta descartável `tmp-finish-render-<uuid4>`
removida por `remove_tree`. FFmpeg ausente falha o teste em vez de pulá-lo.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import unittest
from typing import Any
from uuid import uuid4

from editor import dependencies
from editor.integrity.approval import approve_workdir
from editor.plan import schema
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import _finish_filters, build_ffmpeg_graph
from editor.render.full import render_full
from editor.render.preview import render_preview
from tests.support import remove_tree
from tests.test_captions_plan import caption, segment
from tests.test_captions_render import colored_bounds
from tests.test_decode_windows import graph_arguments
from tests.test_text_style import read_rgb_frame, text_layer


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_WIDTH, SOURCE_HEIGHT = 1280, 720
BAND_EDGE_MARGIN_PX = 4
"""Folga, em pixels, ao redor da borda da faixa onde o H.264 borra a transição preto/imagem."""
BLACK_LIMIT = 60
"""Canal máximo abaixo do qual o pixel conta como preto (a imagem fica sempre acima de 90)."""


def run_ffmpeg(arguments: list[str]) -> bytes:
    """Executa o FFmpeg local e devolve o stdout; falha com o stderr para diagnóstico."""

    result = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *arguments], capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def make_source(path: Path, expression: str) -> None:
    """Gera uma fonte H.264/AAC de 2 s a 25 quadros por segundo; `expression` é o `geq` da luma (cinza, croma neutra)."""

    run_ffmpeg([
        "-y", "-f", "lavfi", "-i",
        f"color=c=gray:s={SOURCE_WIDTH}x{SOURCE_HEIGHT}:r=25:d=2,format=yuv420p,geq=lum='{expression}':cb=128:cr=128",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ])


def band_rows(frame: bytes, width: int, height: int) -> tuple[int, int]:
    """Quantas linhas pretas há em cima e embaixo, lidas na coluna central (o canal máximo abaixo de `BLACK_LIMIT`)."""

    column = width // 2
    black = [max(frame[(row * width + column) * 3 : (row * width + column) * 3 + 3]) < BLACK_LIMIT for row in range(height)]
    top = next((index for index, value in enumerate(black) if not value), height)
    bottom = next((index for index, value in enumerate(reversed(black)) if not value), height)
    return top, bottom


class FinishRenderCase(unittest.TestCase):
    """Base com as fontes sintéticas compartilhadas e a criação de trabalhos descartáveis."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg/FFprobe e gera as fontes: `moving` (luma entre 90 e 190 que muda por quadro) e `flat` (cinza 128)."""

        if dependencies.resolve_executable("ffmpeg") is None or dependencies.resolve_executable("ffprobe") is None:
            raise RuntimeError("FFmpeg e FFprobe locais são obrigatórios para a prova da phase 13.")
        cls.root = PROJECT_ROOT / f"tmp-finish-render-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)
        cls.moving = cls.root / "moving.mp4"
        cls.flat = cls.root / "flat.mp4"
        make_source(cls.moving, "140+50*sin(2*PI*(X/64+T*3))")
        make_source(cls.flat, "128")

    def plan(self, source: Path, **profile_extra: Any) -> dict[str, Any]:
        """Plano 16:9 de um segmento de 2 s com áudio da própria fonte e o `profile` acrescido de `profile_extra`."""

        return {
            "schema_version": 2,
            "profile": {"aspect_ratio": "16:9", **profile_extra},
            "sources": [{"id": "main", "kind": "video", "path": str(source)}],
            "segments": [segment(0, 2)],
            "cuts": [],
            "layers": [],
            "audio_processing": {
                "normalize_loudness": False, "target_lufs": -16,
                "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
            },
        }

    def workdir(self, plan: dict[str, Any]) -> Path:
        """Trabalho novo com o plano gravado."""

        path = self.root / f"work-{uuid4().hex[:10]}"
        path.mkdir()
        (path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return path

    def render_both(self, plan: dict[str, Any]) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """Renderiza a preview, aprova e renderiza a full; devolve o trabalho e os dois resultados."""

        workdir = self.workdir(plan)
        preview = render_preview(workdir)
        approve_workdir(workdir)
        return workdir, preview, render_full(workdir)

    def raw_luma_frames(self, plan: dict[str, Any], width: int, height: int) -> list[bytes]:
        """Luma de 8 bits dos quadros do grafo da full, sem encoder: o que sai do `filter_complex` é comparado pixel a pixel."""

        workdir = self.workdir(plan)
        document, validation = load_validated_plan(workdir)
        graph = build_ffmpeg_graph(document, validation, canvas_width=width, canvas_height=height)
        filter_option = dependencies.ffmpeg_filter_option()
        command = graph_arguments(graph, validation)
        script = workdir / "filter.txt"
        script.write_bytes(graph.filter_complex.encode("utf-8"))
        data = run_ffmpeg([
            *command[1 : command.index(filter_option)], filter_option, str(script),
            "-map", f"[{graph.audio_label}]", "-f", "null", "-",
            "-map", f"[{graph.video_label}]", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ])
        # Só o plano de luma (os primeiros largura x altura bytes de cada quadro): converter para `gray` expandiria
        # a faixa limitada e o arredondamento dependeria do valor da fonte, não só do grão.
        frame_size = width * height * 3 // 2
        self.assertEqual(len(data) % frame_size, 0)
        return [data[offset : offset + width * height] for offset in range(0, len(data), frame_size)]


class NoFinishTests(FinishRenderCase):
    """A1: sem os campos o grafo não ganha filtro; a vinheta 0 também não acrescenta nada."""

    def test_graph_without_the_fields_has_no_finish_filter(self) -> None:
        """Nenhum `vfinish`, `vignette`, `noise` nem `drawbox` aparece no grafo de um plano sem os campos."""

        document, validation = load_validated_plan(self.workdir(self.plan(self.moving)))
        graph = build_ffmpeg_graph(document, validation, canvas_width=1280, canvas_height=720).filter_complex
        for fragment in ("vfinish", "vignette", "noise", "drawbox"):
            self.assertNotIn(fragment, graph)

    def test_vignette_zero_leaves_the_graph_untouched(self) -> None:
        """`vignette: 0` é válido e não muda o grafo; só `grain` e `letterbox` mudam o texto."""

        base_document, base_validation = load_validated_plan(self.workdir(self.plan(self.moving)))
        zero_document, zero_validation = load_validated_plan(self.workdir(self.plan(self.moving, vignette=0)))
        graphs = [
            build_ffmpeg_graph(document, validation, canvas_width=1280, canvas_height=720).filter_complex
            for document, validation in ((base_document, base_validation), (zero_document, zero_validation))
        ]
        self.assertEqual(graphs[0], graphs[1])
        grain_document, grain_validation = load_validated_plan(self.workdir(self.plan(self.moving, grain=5)))
        grain_graph = build_ffmpeg_graph(grain_document, grain_validation, canvas_width=1280, canvas_height=720)
        self.assertIn(f"noise=alls=5:allf=u:all_seed={schema.GRAIN_SEED}", grain_graph.filter_complex)


class LetterboxTests(FinishRenderCase):
    """A2, A4 e A5: faixas medidas por pixel, caixa padrão da legenda e texto por cima da faixa."""

    def test_bands_in_preview_and_full_match_the_ratio_by_pixel(self) -> None:
        """A2: cada render tem faixa preta em cima e embaixo de 0,1281 do canvas e a imagem fora dela."""

        workdir, preview, full = self.render_both(self.plan(self.moving, letterbox="2.39:1"))
        sizes = set()
        for kind, result in (("preview", preview), ("full", full)):
            width, height = result["video"]["width"], result["video"]["height"]
            sizes.add((width, height))
            frame = read_rgb_frame(workdir / f"{kind}.mp4", width, height, frame_index=10)
            top, bottom = band_rows(frame, width, height)
            expected = schema.LETTERBOX_BAND_FRACTION * height
            with self.subTest(kind=kind, size=(width, height)):
                self.assertAlmostEqual(top, expected, delta=BAND_EDGE_MARGIN_PX)
                self.assertAlmostEqual(bottom, expected, delta=BAND_EDGE_MARGIN_PX)
                # A área visível tem a proporção 2.39:1.
                self.assertAlmostEqual(width / (height - top - bottom), 2.39, delta=0.08)
        self.assertEqual(len(sizes), 2, "preview e full precisam ser duas resoluções diferentes")

    def test_without_letterbox_no_row_is_black(self) -> None:
        """Contraprova: sem o campo a mesma fonte não tem linha preta nas bordas."""

        workdir, _, full = self.render_both(self.plan(self.moving))
        width, height = full["video"]["width"], full["video"]["height"]
        frame = read_rgb_frame(workdir / "full.mp4", width, height, frame_index=10)
        self.assertEqual(band_rows(frame, width, height), (0, 0))

    def test_band_formula_is_even_symmetric_and_proportional_at_every_canvas(self) -> None:
        """A conta por `ih` e `iw` dá faixa par, igual em cima e embaixo e a 0,1281 do canvas, inclusive nas frações e em alturas fracionárias."""

        canvases = [
            (1280, 720), (704, 396), (1920, 1080), (3840, 2160), (640, 360), (426, 240), (320, 180),
            (160, 90), (1000, 562), (702, 394), (1366, 768), (854, 480),
        ]
        for width, height in canvases:
            with self.subTest(canvas=(width, height)):
                data = run_ffmpeg([
                    "-f", "lavfi", "-i", f"color=c=white:s={width}x{height}:r=25:d=0.04,format=yuv420p,"
                    + (_finish_filters({"letterbox": "2.39:1"}) or ""),
                    "-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-",
                ])
                column = [data[row * width + width // 2] for row in range(height)]
                top = next(index for index, value in enumerate(column) if value > 100)
                bottom = next(index for index, value in enumerate(reversed(column)) if value > 100)
                self.assertEqual(top, bottom)
                self.assertEqual(top % 2, 0)
                self.assertLessEqual(abs(top - schema.LETTERBOX_BAND_FRACTION * height), 1.5)
                # Os pixels da faixa são pretos em toda a largura, e a imagem não perde coluna.
                self.assertTrue(all(value < 40 for value in data[: top * width]))
                self.assertTrue(all(value > 200 for value in data[top * width : (top + 1) * width]))

    def caption_plan(self, **profile_extra: Any) -> dict[str, Any]:
        """Plano com uma legenda branca de caixa padrão sobre a fonte `moving`."""

        plan = self.plan(self.moving, **profile_extra)
        plan["captions"] = {
            "style": {"font": "Arial Bold", "size_px": 48, "color": "#FFFFFF"},
            "items": [caption(0.4, 1.2, text="WWWW WWWW")],
        }
        return plan

    def test_default_caption_stays_inside_the_visible_area_only_with_letterbox(self) -> None:
        """A4: com letterbox o texto da legenda fica entre as faixas; sem ele a mesma legenda desce até a área da faixa."""

        results = {}
        for letterbox in (True, False):
            workdir, _, full = self.render_both(self.caption_plan(**({"letterbox": "2.39:1"} if letterbox else {})))
            width, height = full["video"]["width"], full["video"]["height"]
            frame = read_rgb_frame(workdir / "full.mp4", width, height, frame_index=20)
            bounds = colored_bounds(frame, width, height, "white")
            self.assertIsNotNone(bounds)
            results[letterbox] = (bounds, round(schema.LETTERBOX_BAND_FRACTION * height))
        (_, _, top, bottom), band = results[True]
        self.assertGreaterEqual(top, band)
        self.assertLess(bottom, 720 - band)
        self.assertGreaterEqual(results[False][0][3], 720 - results[False][1])

    def test_text_layer_shows_on_top_of_the_band(self) -> None:
        """A5: texto branco numa camada sobre a faixa de cima aparece por cima do preto."""

        plan = self.plan(self.moving, letterbox="2.39:1")
        plan["layers"] = [text_layer(start_s=0, end_s=2, x=0.1, y=0.0, width=0.8, height=0.08, text="CAMADA", font="Arial Bold", size_px=40)]
        workdir, _, full = self.render_both(plan)
        width, height = full["video"]["width"], full["video"]["height"]
        frame = read_rgb_frame(workdir / "full.mp4", width, height, frame_index=20)
        bounds = colored_bounds(frame, width, height, "white")
        self.assertIsNotNone(bounds)
        _, _, top, bottom = bounds
        self.assertLess(bottom, round(schema.LETTERBOX_BAND_FRACTION * height) - BAND_EDGE_MARGIN_PX)
        self.assertGreaterEqual(top, 0)


class GrainAndVignetteTests(FinishRenderCase):
    """A7 e A8: grão estático repetível e vinheta mais escura nos cantos."""

    def test_grain_pattern_is_the_same_in_different_frames_and_runs(self) -> None:
        """A7: a diferença para o quadro sem grão é a mesma em quadros diferentes e a saída se repete."""

        plan = lambda **extra: self.plan(self.moving, max_full_width=320, **extra)
        plain = self.raw_luma_frames(plan(), 320, 180)
        grainy = self.raw_luma_frames(plan(grain=10), 320, 180)
        again = self.raw_luma_frames(plan(grain=10), 320, 180)
        self.assertEqual(len(plain), len(grainy))
        self.assertNotEqual(plain[0], plain[10], "a fonte precisa mudar entre os quadros")
        pattern = lambda index: [b - a for a, b in zip(plain[index], grainy[index])]
        first, later = pattern(0), pattern(10)
        self.assertTrue(first == later, 'o padrão de grão muda entre quadros')
        self.assertGreater(len(set(first)), 3, "o grão precisa variar de pixel para pixel")
        self.assertEqual(
            hashlib.sha256(b"".join(grainy)).hexdigest(), hashlib.sha256(b"".join(again)).hexdigest()
        )

    def test_vignette_darkens_the_corners_more_than_the_center(self) -> None:
        """A8: numa fonte plana os cantos ficam mais escuros que o centro, mais com 1 que com 0,5, e o centro não escurece."""

        def corner_and_center(vignette: float | None) -> tuple[float, float]:
            profile = {} if vignette is None else {"vignette": vignette}
            workdir, _, full = self.render_both(self.plan(self.flat, **profile))
            width, height = full["video"]["width"], full["video"]["height"]
            frame = read_rgb_frame(workdir / "full.mp4", width, height, frame_index=10)

            def mean(x0: int, y0: int) -> float:
                values = [frame[((y0 + y) * width + x0 + x) * 3] for y in range(8) for x in range(8)]
                return sum(values) / len(values)

            corners = [mean(0, 0), mean(width - 8, 0), mean(0, height - 8), mean(width - 8, height - 8)]
            return sum(corners) / 4, mean(width // 2 - 4, height // 2 - 4)

        plain_corner, plain_center = corner_and_center(None)
        strong_corner, strong_center = corner_and_center(1.0)
        soft_corner, _ = corner_and_center(0.5)
        self.assertLess(strong_corner, strong_center - 30)
        self.assertLess(strong_corner, soft_corner)
        self.assertLess(soft_corner, plain_corner)
        self.assertAlmostEqual(strong_center, plain_center, delta=3)


if __name__ == "__main__":
    unittest.main()
