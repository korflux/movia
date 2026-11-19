"""Phase 13, passo 3 (A9): a revisão ao vivo e o scrub mostram, com letterbox, grão e vinheta, o quadro da full.

O acabamento (`ffmpeg_graph._finish_filters`) vive no grafo único que a full, o stream, o scrub e a janela da
revisão compartilham, então `render/live.py` não muda; estes testes provam a equivalência quadro a quadro:

1. stream a partir de T (início, meio de segmento, corte e perto do fim) contra o `framemd5` da full;
2. quadro de scrub contra o mesmo quadro da full;
3. janelas da revisão (`prepare_review_video`), inclusive iniciadas no meio, contra a full;
4. a chave da janela do cache muda sozinha com cada campo, e o acabamento fica fora das camadas (o texto não
   leva grão nem vinheta).
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from typing import Any

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render import live
from tests.test_decode_windows import plan, segment
from tests.test_live_stream import (
    TEXT_LAYER,
    LiveStreamTestCase,
    full_outputs,
    live_outputs,
    live_workdir,
    load,
    parse_framemd5,
)

FINISH = {"letterbox": "2.39:1", "grain": 12, "vignette": 0.6}
"""Os três acabamentos juntos, o caso em que cada filtro pode atrapalhar a ordem dos outros."""


def finished_plan(segments: list[dict[str, Any]], *, layers: list[dict[str, Any]] | None = None,
                  profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Plano da fonte sintética (160x90) com o `profile` acrescido do acabamento dado (padrão: os três campos)."""

    document = plan(segments, layers=layers)
    document["profile"] = {**document["profile"], **(FINISH if profile is None else profile)}
    return document


def window_digests(workdir: Path, state: live.LiveRender) -> list[str]:
    """`md5` dos quadros que o grafo da janela entrega (como a revisão os consome: sem `-r`, na ordem)."""

    exe = str(dependencies.resolve_executable("ffmpeg"))
    with live.filter_script(workdir, state) as script:
        output = ["-map", f"[{state.graph.video_label}]", "-fps_mode", "passthrough", "-an", "-f", "framemd5", "pipe:1"]
        raw = subprocess.run([exe, *live.live_arguments(state, script, output)],
                             capture_output=True, check=True, timeout=120).stdout.decode()
    return [digest for _, _, digest in parse_framemd5(raw)]


class FinishEquivalenceTests(LiveStreamTestCase):
    """Stream, scrub e janela da revisão contra a full, com os três acabamentos e uma camada de texto."""

    def test_stream_and_scrub_from_any_instant_equal_the_full(self) -> None:
        """T no início, no meio de segmento, num corte e perto do fim: os quadros são os da full; o scrub também."""

        document = finished_plan([segment(2, 6), segment(10, 14), segment(20, 24)], layers=[TEXT_LAYER])
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, document)
            reference = full_outputs(workdir, document, validation)
            plain_document, plain_validation = load(workdir, {**document, "profile": {"aspect_ratio": "16:9"}})
            plain = full_outputs(workdir, plain_document, plain_validation)
            self.assertNotEqual([digest for _, _, digest in reference.frames],
                                [digest for _, _, digest in plain.frames], "o acabamento precisa mudar os quadros")
            document, validation = load(workdir, document)
            for start in (0, 1.0, 5.0, 6.04, 8.0, 11.96):
                with self.subTest(parte="stream", t=start):
                    state, produced = live_outputs(workdir, document, validation, start)
                    first = round(start * state.frame_rate)
                    self.assertEqual(
                        [digest for _, _, digest in produced.frames],
                        [digest for _, _, digest in reference.frames[first:]],
                    )
                with self.subTest(parte="scrub", t=start):
                    scrub = live.prepare_live(workdir, document, validation, start, "full", audio=False)
                    tail = ["-map", f"[{scrub.graph.video_label}]", "-frames:v", "1", "-an", "-f", "framemd5", "-"]
                    with live.filter_script(workdir, scrub) as script:
                        result = subprocess.run(
                            [str(dependencies.resolve_executable("ffmpeg")), *live.live_arguments(scrub, script, tail)],
                            capture_output=True, check=True, timeout=120,
                        ).stdout.decode()
                    self.assertEqual([digest for _, _, digest in parse_framemd5(result)],
                                     [reference.frames[round(start * scrub.frame_rate)][2]])

    def test_review_windows_equal_the_full_including_one_starting_mid_window(self) -> None:
        """Janelas da revisão (`full`) a partir do início, de um quadro qualquer e do meio de um segmento batem com a full."""

        document = finished_plan([segment(2, 6)], layers=[{**TEXT_LAYER, "start_s": 0.5, "end_s": 3.5}])
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, document)
            reference = [digest for _, _, digest in full_outputs(workdir, document, validation).frames]
            self.assertEqual(len(reference), 100)
            document, validation = load(workdir, document)
            for first, count in ((0, 100), (0, 30), (1, 25), (33, 30), (61, 39), (99, 1)):
                with self.subTest(janela=(first, count)):
                    state = live.prepare_review_video(workdir, document, validation, first, count, "full")
                    self.assertEqual(window_digests(workdir, state), reference[first:first + count])

    def test_review_window_key_changes_with_each_finishing_field(self) -> None:
        """A chave de conteúdo da janela vem do grafo: cada campo (e o valor) a muda sozinha e a ausência a mantém."""

        keys = {}
        with live_workdir() as workdir:
            self.install_sources(workdir)
            variants = {
                "nenhum": {},
                "letterbox": {"letterbox": "2.39:1"},
                "grain": {"grain": 12},
                "grain_outro": {"grain": 13},
                "vignette": {"vignette": 0.6},
                "vignette_outra": {"vignette": 0.7},
                "vignette_zero": {"vignette": 0},
            }
            for name, profile in variants.items():
                document, validation = load(workdir, finished_plan([segment(2, 6)], profile=profile))
                keys[name] = live.review_window_key(workdir, document, validation, 0, 25, "1/2")
        self.assertEqual(keys["vignette_zero"], keys["nenhum"], "vinheta 0 não muda nada, então a chave é a mesma")
        distinct = {name: key for name, key in keys.items() if name != "vignette_zero"}
        self.assertEqual(len(set(distinct.values())), len(distinct))

    def test_text_layer_stays_free_of_grain_and_vignette(self) -> None:
        """Os filtros de acabamento entram antes da camada de texto no grafo, então o texto não os recebe."""

        document = finished_plan([segment(2, 6)], layers=[{**TEXT_LAYER, "end_s": 3.5}])
        with live_workdir() as workdir:
            self.install_sources(workdir)
            document, validation = load(workdir, document)
            from editor.render.ffmpeg_graph import build_ffmpeg_graph

            graph = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90).filter_complex
        self.assertLess(graph.index("vignette="), graph.index("noise="))
        self.assertLess(graph.index("noise="), graph.index("drawbox="))
        self.assertLess(graph.index("drawbox="), graph.index("textlayer0"))


if __name__ == "__main__":
    unittest.main()
