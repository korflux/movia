"""Quadros da janela da revisão em segmentos curtos com `reframe` e `motion` (phase 19, passo 6: A17 e A18).

O `overlay` com `shortest=1` de `_scaled_overlay_graph` entregava um quadro a menos num segmento curto de `reframe` ou
`motion`; o `concat` da revisão propagava a falta e a janela saía com 149 de 150 quadros, o que `_validate_video` recusa
(`GET /api/review/video` respondia 500). A revisão repõe o último quadro da base antes do `overlay` (`tpad` no ramo com
origem de fonte); a full e a preview ficam como na 2.11.0 (A18: `tests.test_reframe` guarda o grafo delas e aqui se conta
o mesmo plano nas duas). FFmpeg real e fontes geradas num trabalho temporário; nada do projeto é simulado.
"""

from __future__ import annotations

import json
import math
import subprocess
from fractions import Fraction
import unittest
from typing import Any

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render import live
from tests.support import require_tools
from tests.test_decode_windows import plan, segment
from tests.test_live_stream import live_workdir, parse_framemd5

# 12 segmentos contíguos de 0,661 a 1,496 s a 25 quadros por segundo; o de índice 8 (8,003 a 8,873 s) leva o zoom e a
# janela de 150 quadros desde o 80 o atravessa: sem a correção ela sai com 149 quadros (a grade inteira, com 306 de 307).
CUTS = (
    (0.0, 0.852), (0.852, 1.965), (1.965, 2.929), (2.929, 4.092), (4.092, 5.274), (5.274, 5.98),
    (5.98, 6.641), (6.641, 8.003), (8.003, 8.873), (8.873, 9.722), (9.722, 11.218), (11.218, 12.268),
)
ZOOMED = 8
WINDOW_FIRST, WINDOW_COUNT = 80, 150
VARIANTS = {
    "reframe": {"reframe": {"keyframes": [
        {"t_s": 0, "x": 0.4, "y": 0.5, "zoom": 1.05, "interpolation": "ease"},
        {"t_s": 0.5, "x": 0.6, "y": 0.5, "zoom": 1.4, "interpolation": "linear"},
    ]}},
    "motion": {"motion": {"from": {"x": 0.5, "y": 0.5, "zoom": 1}, "to": {"x": 0.6, "y": 0.4, "zoom": 1.5}}},
}


def build_plan(variant: dict[str, Any]) -> dict[str, Any]:
    """Plano de 12 segmentos mudos sobre `main`, com o `variant` de zoom no de índice `ZOOMED`."""

    segments = []
    for index, (start, end) in enumerate(CUTS):
        item = segment(start, end, mode="mute", tracks=[])
        if index == ZOOMED:
            item["video"].update({"fit": "crop", **variant})
        segments.append(item)
    return plan(segments)


class ReviewZoomFramesTests(unittest.TestCase):
    """A janela que cruza segmentos curtos com zoom sai com a contagem e o conteúdo da grade inteira."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    @staticmethod
    def _make_source(path: Any) -> None:
        """Fonte H.264 160x90 a 25 quadros, 14 s, sem áudio."""

        subprocess.run(
            [str(dependencies.resolve_executable("ffmpeg")), "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=160x90:rate=25:duration=14", "-c:v", "libx264", "-g", "50", "-pix_fmt", "yuv420p",
             "-an", "-y", str(path)], capture_output=True, check=True, timeout=60)

    @staticmethod
    def _frames(root: Any, state: Any) -> list[str]:
        """Resumos dos quadros que o grafo da revisão entrega, um por quadro da grade (sem `-r` nem `-frames:v`)."""

        with live.filter_script(root, state) as script:
            output = ["-map", f"[{state.graph.video_label}]", "-fps_mode", "passthrough", "-an", "-f", "framemd5",
                      "pipe:1"]
            raw = subprocess.run([str(dependencies.resolve_executable("ffmpeg")),
                                  *live.live_arguments(state, script, output)],
                                 capture_output=True, check=True, timeout=120).stdout.decode()
        return [digest for _, _, digest in parse_framemd5(raw)]

    def test_a17_a_janela_tem_os_quadros_da_grade_e_o_conteudo_da_grade_inteira(self) -> None:
        """A17: a janela de 150 quadros cruzando o segmento com `reframe` ou `motion` tem 150 quadros, iguais aos da grade inteira, e passa em `_validate_video`."""

        from editor.ui.review import ReviewManager

        for name, variant in VARIANTS.items():
            with self.subTest(zoom=name), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4")
                (root / "plan.json").write_text(json.dumps(build_plan(variant)), encoding="utf-8")
                document, validation = load_validated_plan(root)
                total = math.ceil(Fraction(str(validation["timeline"]["duration_seconds"])) * 25)
                self.assertGreater(total, WINDOW_FIRST + WINDOW_COUNT)
                whole_state = live.prepare_review_video(root, document, validation, 0, total, "full")
                whole = self._frames(root, whole_state)
                self.assertEqual(len(whole), total)
                state = live.prepare_review_video(root, document, validation, WINDOW_FIRST, WINDOW_COUNT, "full")
                window = self._frames(root, state)
                self.assertEqual(len(window), WINDOW_COUNT)
                self.assertEqual(window, whole[WINDOW_FIRST:WINDOW_FIRST + WINDOW_COUNT])
                # O caminho do produto: codifica a janela e a confere como o servidor, que respondia 500 aqui.
                with live.filter_script(root, state) as script:
                    encoded = subprocess.run(
                        [str(dependencies.resolve_executable("ffmpeg")),
                         *live.live_arguments(state, script, live.review_video_output_arguments(state))],
                        capture_output=True, check=True, timeout=120).stdout
                target = root / "janela.mp4"
                target.write_bytes(encoded)
                ReviewManager._validate_video(target, state)

    def test_a18_preview_full_e_revisao_seguem_a_mesma_grade_com_o_quadro_clonado_na_base(self) -> None:
        """A18 (2.25.0): full, preview e revisão põem o mesmo `tpad` na base do segmento com zoom e seguem a grade do plano.

        Até a 2.24.0 só a revisão tinha o `tpad` e a full concatenava sem grade (RENDER-09). Desde a 2.25.0 a full e a
        preview também seguem a grade de quadros do plano (`ffmpeg_graph._frame_grid_chain`), então o segmento com zoom
        ocupa as mesmas vagas, com a mesma reposição do quadro que o `overlay` deixava de entregar.
        """

        from editor.render.ffmpeg_graph import build_ffmpeg_graph

        for name, variant in VARIANTS.items():
            with self.subTest(zoom=name), live_workdir() as root:
                self._make_source(root / "sources" / "main.mp4")
                (root / "plan.json").write_text(json.dumps(build_plan(variant)), encoding="utf-8")
                document, validation = load_validated_plan(root)
                review = live.prepare_review_video(root, document, validation, 205, 10, "full")
                for graph in (
                    *(build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90, windows=windows)
                      for windows in (False, True)),
                    review.graph,
                ):
                    base_chain = graph.filter_complex.split(f"[v{ZOOMED}base]")[0].split(";")[-1]
                    self.assertIn("tpad=stop_mode=clone:stop=1", base_chain)
                    self.assertIn(f"[vgrid{ZOOMED}]", graph.filter_complex)


if __name__ == "__main__":
    unittest.main()
