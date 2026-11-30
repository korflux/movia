"""Caixa de fundo por linha (`box.mode: "line"`, 2.17.0), lida no luma sem perdas do grafo da full.

Duas linhas de larguras diferentes ("LINHA BEM LONGA" e "X"), texto branco, caixa preta opaca e fundo cinza. No modo
`block` (padrão) a caixa da segunda linha vai até a largura da primeira; no modo `line` cada linha tem a caixa da própria
largura, e o texto de cada linha fica dentro da caixa dela. Uma linha só fica igual ao bloco (mesmo grafo), e `mode`
fora de `block` e `line` é `PLAN_INVALID`.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from uuid import uuid4

from editor import dependencies
from editor.contracts import CliError
from editor.plan.validation import load_validated_plan
from editor.render.ffmpeg_graph import build_ffmpeg_graph
from tests.support import remove_tree, require_tools
from tests.test_decode_windows import graph_arguments

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 640, 360
GRAY, DARK, LIGHT = 128, 40, 200


class TextBoxLineTests(unittest.TestCase):
    """Caixa por bloco contra caixa por linha, em pixels."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def setUp(self) -> None:
        self.root = PROJECT_ROOT / f"tmp-text-box-lines-{uuid4().hex}"
        (self.root / "sources").mkdir(parents=True)
        self.addCleanup(remove_tree, self.root)
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c=0x808080:size={WIDTH}x{HEIGHT}:rate=25:duration=1", "-c:v", "libx264", "-qp", "0",
                        "-pix_fmt", "yuv420p", str(self.root / "sources" / "fundo.mp4")], check=True, capture_output=True)

    def plan(self, text: str, box: dict) -> dict:
        return {
            "schema_version": 2,
            "profile": {"aspect_ratio": "16:9"},
            "sources": [{"id": "fundo", "kind": "video", "path": "sources/fundo.mp4"}],
            "segments": [{"video": {"source_id": "fundo", "in_s": 0, "out_s": 1, "fit": "preserve"},
                          "audio": {"mode": "mute", "tracks": []}}],
            "cuts": [],
            "layers": [{"type": "text", "start_s": 0, "end_s": 1, "x": 0.1, "y": 0.2, "width": 0.8, "height": 0.6,
                        "text": text, "font": "Arial Bold", "size_px": 40, "color": "#FFFFFF", "align": "left",
                        "wrap": False, "box": box}],
            "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                                 "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
        }

    def graph(self, text: str, box: dict) -> tuple[str, dict]:
        (self.root / "plan.json").write_text(json.dumps(self.plan(text, box)), encoding="utf-8")
        document, validation = load_validated_plan(self.root)
        return build_ffmpeg_graph(document, validation, canvas_width=WIDTH, canvas_height=HEIGHT), validation

    def luma(self, text: str, box: dict) -> bytes:
        """Luma do primeiro quadro do grafo da full (sem encoder)."""

        graph, validation = self.graph(text, box)
        option = dependencies.ffmpeg_filter_option()
        arguments = graph_arguments(graph, validation)
        script = self.root / f"filter-{uuid4().hex}.txt"
        script.write_bytes(graph.filter_complex.encode("utf-8"))
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", *arguments[: arguments.index(option)], option,
                   str(script), "-map", f"[{graph.video_label}]", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray",
                   "-"]
        data = subprocess.run(command, capture_output=True, check=True).stdout
        self.assertEqual(len(data), WIDTH * HEIGHT)
        return data

    def row_spans(self, data: bytes) -> list[tuple[int, int, int]]:
        """Por linha de pixels com caixa: `(y, primeiro x escuro, último x escuro)`, os pixels da caixa preta."""

        spans = []
        for y in range(HEIGHT):
            row = data[y * WIDTH:(y + 1) * WIDTH]
            dark = [x for x, value in enumerate(row) if value < DARK]
            if dark:
                spans.append((y, dark[0], dark[-1]))
        return spans

    def test_line_mode_gives_each_line_its_own_box_and_keeps_the_text_inside(self) -> None:
        text = "LINHA BEM LONGA\nX"
        block = self.row_spans(self.luma(text, {"color": "#000000", "padding_px": 6}))
        line = self.row_spans(self.luma(text, {"color": "#000000", "padding_px": 6, "mode": "line"}))
        self.assertTrue(block and line)
        block_right = {right for _, _, right in block}
        # Bloco: todas as linhas de pixels da caixa vão até a borda direita da linha mais longa.
        self.assertEqual(len(block_right), 1)
        widest = max(block_right)
        # Linha: a caixa da segunda linha (a de baixo) termina bem antes da da primeira.
        top_rights = [right for y, _, right in line if y < line[0][0] + 20]
        bottom_rights = [right for y, _, right in line if y > line[-1][0] - 20]
        self.assertGreater(min(top_rights), widest - 3)
        self.assertLess(max(bottom_rights), widest - 150)
        data = self.luma(text, {"color": "#000000", "padding_px": 6, "mode": "line"})
        boxes = {y: (left, right) for y, left, right in line}
        for y in range(HEIGHT):
            row = data[y * WIDTH:(y + 1) * WIDTH]
            for x, value in enumerate(row):
                if value > LIGHT:
                    # Todo pixel branco do texto está dentro da caixa da linha dele.
                    self.assertIn(y, boxes, (x, y))
                    self.assertGreaterEqual(x, boxes[y][0])
                    self.assertLessEqual(x, boxes[y][1])

    def test_single_line_keeps_the_block_graph_and_an_unknown_mode_is_refused(self) -> None:
        block, _ = self.graph("SO UMA", {"padding_px": 6})
        line, _ = self.graph("SO UMA", {"padding_px": 6, "mode": "line"})
        self.assertEqual(block.filter_complex, line.filter_complex)
        two, _ = self.graph("A\nB", {"padding_px": 6, "mode": "line"})
        self.assertIn("+1*lh", two.filter_complex)
        with self.assertRaises(CliError) as refused:
            self.graph("A", {"mode": "linha"})
        self.assertIn("box.mode", refused.exception.message)


if __name__ == "__main__":
    unittest.main()
