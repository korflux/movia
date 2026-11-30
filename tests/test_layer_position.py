"""Camadas de imagem e de vídeo com precisão de 1 pixel (2.17.0): o overlay em 4:4:4 respeita x e y ímpares.

Em 4:2:0 o `overlay` arredondava a posição a pixel par, e a camada saía até 1 pixel fora de `left` e `top`. Aqui uma
camada branca de 16x16 é posta sobre fundo preto em posições ímpares e pares, e a borda é lida no luma sem perdas do
grafo da full (sem encoder), como o x264 o receberia. O `yuv420p` da saída é conferido pela publicação (RENDER-06) nos
testes de render de camadas.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from uuid import uuid4

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from tests.support import remove_tree, require_tools
from tests.test_decode_windows import graph_arguments

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 320, 180


def ffmpeg(*arguments: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *arguments],
                   check=True, capture_output=True)


class LayerPositionTests(unittest.TestCase):
    """A borda da camada fica exatamente no pixel pedido."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-layer-position-{uuid4().hex}"
        (self.root / "sources").mkdir(parents=True)
        self.addCleanup(remove_tree, self.root)
        ffmpeg("-f", "lavfi", "-i", f"color=c=black:size={WIDTH}x{HEIGHT}:rate=25:duration=1", "-c:v", "libx264",
               "-qp", "0", "-pix_fmt", "yuv420p", str(self.root / "sources" / "fundo.mp4"))
        ffmpeg("-f", "lavfi", "-i", "color=c=white:size=16x16", "-frames:v", "1", str(self.root / "sources" / "quadro.png"))

    def first_frame_luma(self, left: int, top: int, fit: str = "crop", box_width: int = 16) -> bytes:
        """Luma do primeiro quadro do grafo da full com a caixa da camada em `(left, top)`, de `box_width` x 16 pixels."""

        document = {
            "schema_version": 2,
            "profile": {"aspect_ratio": "16:9"},
            "sources": [{"id": "fundo", "kind": "video", "path": "sources/fundo.mp4"},
                        {"id": "quadro", "kind": "image", "path": "sources/quadro.png"}],
            "segments": [{"video": {"source_id": "fundo", "in_s": 0, "out_s": 1, "fit": "preserve"},
                          "audio": {"mode": "mute", "tracks": []}}],
            "cuts": [],
            # Meio pixel a mais na posição e um quarto a menos no tamanho, para o truncamento do início e o arredondamento do fim
            # (`_media_layer_filter`) caírem no pixel pedido sem erro de ponto flutuante: 16 pixels a partir de `left`.
            "layers": [{"type": "image", "source_id": "quadro", "start_s": 0, "end_s": 1, "fit": fit,
                        "x": (left + 0.5) / WIDTH, "y": (top + 0.5) / HEIGHT,
                        "width": (box_width - 0.75) / WIDTH, "height": 15.25 / HEIGHT}],
            "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                                 "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
        }
        (self.root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        document, validation = load_validated_plan(self.root)
        graph = build_ffmpeg_graph(document, validation, canvas_width=WIDTH, canvas_height=HEIGHT)
        filter_option = dependencies.ffmpeg_filter_option()
        arguments = graph_arguments(graph, validation)
        script = self.root / f"filter-{uuid4().hex}.txt"
        script.write_bytes(graph.filter_complex.encode("utf-8"))
        inputs = arguments[: arguments.index(filter_option)]
        base = ["ffmpeg", "-hide_banner", "-loglevel", "error", *inputs, filter_option, str(script),
                "-map", f"[{graph.video_label}]", "-frames:v", "1"]
        return subprocess.run([*base, "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout

    def test_layer_edges_land_on_odd_and_even_pixels(self) -> None:
        for left, top in ((33, 21), (34, 22), (101, 57)):
            with self.subTest(left=left, top=top):
                luma = self.first_frame_luma(left, top)
                self.assertEqual(len(luma), WIDTH * HEIGHT)
                row = luma[(top + 8) * WIDTH:(top + 9) * WIDTH]
                column = bytes(luma[y * WIDTH + left + 8] for y in range(HEIGHT))
                self.assertEqual(next(x for x, value in enumerate(row) if value > 128), left)
                self.assertEqual(next(y for y, value in enumerate(column) if value > 128), top)
                self.assertEqual(sum(1 for value in row if value > 128), 16)
                self.assertEqual(sum(1 for value in column if value > 128), 16)

    def test_contain_centers_the_layer_in_the_box_on_the_exact_pixel(self) -> None:
        """`contain` do quadrado de 16 numa caixa de 22x16: 3 pixels de folga de cada lado, a partir de `left`."""

        for left in (40, 41):
            with self.subTest(left=left):
                luma = self.first_frame_luma(left, 30, fit="contain", box_width=22)
                row = luma[38 * WIDTH:39 * WIDTH]
                self.assertEqual(next(x for x, value in enumerate(row) if value > 128), left + 3)
                self.assertEqual(sum(1 for value in row if value > 128), 16)


if __name__ == "__main__":
    unittest.main()
