"""Testes da revisão com `cuts[].crossfade` (phase 18, passo 4: A7).

A7: o áudio da revisão desde T (`build_review_audio_graph` e `build_ffmpeg_graph` com `time_window`, o mesmo grafo do stream
ao vivo) é o trecho `[T, fim]` do áudio da full, amostra a amostra, com T no meio da sobreposição do crossfade, sem limiter e
sem normalização. A referência é a full real (`build_ffmpeg_graph(..., windows=True)` sem janela de tempo), não a revisão em
T=0. Também fixa que mudar `crossfade` troca a chave do áudio da revisão (`live.review_audio_key`) e NÃO troca a chave das
janelas de vídeo (`live.review_window_key`), porque o vídeo ao vivo usa `live._without_audio`. FFmpeg real e fontes geradas
(ruído de sementes diferentes, de `tests/test_crossfade_render.py`); nada do projeto é simulado.
"""

from __future__ import annotations

import json
import unittest

from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import build_ffmpeg_graph, build_review_audio_graph
from editor.render.windows import TimeWindow
from tests.support import require_tools
from tests.test_audio_tracks_review import FRAME_BYTES, SAMPLE_RATE, audio_pcm, full_pcm
from tests.test_crossfade_render import cut_plan, workdir_with

# Instantes de T (s). O corte J de 1 s tem a sobreposição em [2, 3] e o L em [3, 4]; 2,4 e 3,37 estão no meio, 2,0 e 3,0 nas
# bordas, 2,9876543 e 3,5432101 fora da grade de amostras, 0,5 antes do crossfade e 5,0 depois dele.
J_STARTS = (0.5, 2.0, 2.4, 2.9876543, 3.5, 5.0)
L_STARTS = (0.5, 3.0, 3.37, 3.5432101, 4.5, 5.0)


class CrossfadeReviewTests(unittest.TestCase):
    """Revisão desde T com crossfade, comparada amostra a amostra com a full."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe."""

        require_tools("ffmpeg", "ffprobe")

    def assert_review_equals_full(self, cut_type: str, starts: tuple[float, ...]) -> None:
        """Revisão (grafo de áudio e grafo do stream) desde cada T igual ao trecho `[T, fim]` da full."""

        with workdir_with(cut_plan(cut_type, True)) as workdir:
            document, validation = load_validated_plan(workdir)
            full = full_pcm(workdir, document, validation)
            self.assertGreater(len(full), 6 * SAMPLE_RATE * FRAME_BYTES - 1000)
            for start in starts:
                tail = full[int(round(start * SAMPLE_RATE)) * FRAME_BYTES:]
                with self.subTest(cut_type=cut_type, start_s=start, graph="review_audio"):
                    shifted = audio_pcm(workdir, build_review_audio_graph(document, validation, start), validation)
                    self.assertEqual(len(shifted), len(tail))
                    self.assertEqual(shifted, tail)
                with self.subTest(cut_type=cut_type, start_s=start, graph="stream"):
                    graph = build_ffmpeg_graph(
                        document, validation, canvas_width=160, canvas_height=90, windows=True,
                        time_window=TimeWindow(start),
                    )
                    self.assertEqual(audio_pcm(workdir, graph, validation), tail)

    def test_a7_corte_j_a_revisao_desde_t_no_meio_do_crossfade_e_identica_a_full(self) -> None:
        """A7: num corte J com crossfade, o PCM da revisão desde T (inclusive no meio da sobreposição) é o da full."""

        self.assert_review_equals_full("j", J_STARTS)

    def test_a7_corte_l_a_revisao_desde_t_no_meio_do_crossfade_e_identica_a_full(self) -> None:
        """A7: o mesmo num corte L."""

        self.assert_review_equals_full("l", L_STARTS)

    def test_a7_a_chave_do_audio_muda_com_crossfade_e_a_das_janelas_de_video_nao(self) -> None:
        """A7 (consumidores): `crossfade` troca `review_audio_key` e deixa `review_window_key` igual; o vídeo ao vivo não leva fade."""

        with workdir_with(cut_plan("j", None)) as workdir:
            document, validation = load_validated_plan(workdir)
            audio_key = live.review_audio_key(workdir, document, validation)
            video_key = live.review_window_key(workdir, document, validation, 0, 25, "full")
            self.assertEqual(live.review_audio_key(workdir, document, validation), audio_key)

            changed = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            changed["cuts"][0]["crossfade"] = True
            (workdir / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
            crossed_document, crossed_validation = load_validated_plan(workdir)
            crossed_audio_key = live.review_audio_key(workdir, crossed_document, crossed_validation)
            crossed_video_key = live.review_window_key(workdir, crossed_document, crossed_validation, 0, 25, "full")
            video = live.prepare_live(workdir, crossed_document, crossed_validation, 2.0, "full", audio=False)
            with_audio = live.prepare_live(workdir, crossed_document, crossed_validation, 2.0, "full", audio=True)

        self.assertIsNotNone(audio_key)
        self.assertNotEqual(crossed_audio_key, audio_key)
        self.assertEqual(crossed_video_key, video_key)
        self.assertNotIn("qsin", video.graph.filter_complex)
        self.assertIn("curve=qsin", with_audio.graph.filter_complex)


if __name__ == "__main__":
    unittest.main()
