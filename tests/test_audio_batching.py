"""Testes do áudio em blocos (`ffmpeg_graph.batched_audio_inputs`): o mix da revisão e da medição sai igual, mais rápido.

A prova central executa o grafo de sempre (`build_review_audio_graph`) e o grafo em blocos com as mesmas entradas reais
e compara o PCM f32 byte a byte, em T=0 e a partir de instantes no meio da montagem, em três planos: o do golden da
2.11.0 (cortes J com crossfade e L, segmento `mix`, trilhas `voice`, `music` com `loop` e fades e `effect` com pontos),
o mesmo com ducking ligado e um plano de 30 cortes da mesma fonte com janelas de decode. Depois vêm a forma do grafo
(`asetnsamples` e `asplit` só na entrada lida por dois ou mais ramos, cada ramo com a própria saída) e a fronteira: o
grafo que `build_review_audio_graph` devolve, as chaves do cache e o grafo da full não mudam.
"""

from __future__ import annotations

from pathlib import Path
import re
import unittest
from unittest import mock

from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import AUDIO_BATCH_SAMPLES, FfmpegGraph, batched_audio_inputs, build_review_audio_graph
from tests.support import require_tools
from tests.test_audio_tracks_review import audio_pcm
from tests.test_decode_windows import create_gop_source, plan as windows_plan, segment as windows_segment
from tests.test_ducking_render import golden_plan, golden_workdir
from tests.test_live_stream import live_workdir, load


def ducking_plan() -> dict[str, object]:
    """O plano do golden da 2.11.0 com o ducking padrão ligado (a fala é injetada na validação, como em `DuckingGraphTests`)."""

    document = golden_plan()
    document["audio_processing"] = {"ducking": {}}
    return document


def many_cuts_plan() -> dict[str, object]:
    """30 cortes de 0,6 s da mesma fonte de 30 s, com lacunas: uma entrada lida por dezenas de ramos e janelas de decode."""

    return windows_plan([windows_segment(index * 0.95, index * 0.95 + 0.6) for index in range(30)])


class AudioBatchingGraphTests(unittest.TestCase):
    """Forma do grafo em blocos, sem FFmpeg."""

    def graph(self, text: str) -> FfmpegGraph:
        return FfmpegGraph(text, "", "aglobal", ("a", "b"), True)

    def test_shared_input_gets_one_stage_and_each_branch_its_own_output_in_order(self) -> None:
        text = "[0:a:0]atrim=start=0:end=1[x0];[1:a:0]atrim=start=0:end=1[y];[0:a:0]atrim=start=2:end=3[x1];[x0][y][x1]amix=inputs=3[aglobal]"
        batched = batched_audio_inputs(self.graph(text)).filter_complex
        self.assertEqual(
            batched,
            f"[0:a:0]asetnsamples=n={AUDIO_BATCH_SAMPLES}:p=0,asplit=2[abatch0s0][abatch0s1];"
            "[abatch0s0]atrim=start=0:end=1[x0];[1:a:0]atrim=start=0:end=1[y];"
            "[abatch0s1]atrim=start=2:end=3[x1];[x0][y][x1]amix=inputs=3[aglobal]",
        )

    def test_graph_without_shared_input_or_empty_is_returned_intact(self) -> None:
        single = self.graph("[0:a:0]atrim=start=0:end=1[aglobal]")
        self.assertIs(batched_audio_inputs(single), single)
        empty = FfmpegGraph("", "", None, (), False)
        self.assertIs(batched_audio_inputs(empty), empty)


class AudioBatchingPcmTests(unittest.TestCase):
    """PCM do grafo em blocos igual ao do grafo de sempre, com FFmpeg real."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def assert_same_pcm(self, workdir: Path, document: dict, validation: dict, starts: tuple[float, ...]) -> None:
        """Para cada T: o grafo em blocos tem o estágio e entrega o mesmo PCM, não vazio, que o grafo de sempre."""

        for start in starts:
            with self.subTest(start_s=start):
                original = build_review_audio_graph(document, validation, start)
                batched = batched_audio_inputs(original)
                self.assertIn("asplit=", batched.filter_complex, "o plano precisa ler uma entrada por vários ramos")
                expected = audio_pcm(workdir, original, validation)
                self.assertGreater(len(expected), 0)
                self.assertTrue(audio_pcm(workdir, batched, validation) == expected, "PCM em blocos difere do grafo de sempre")

    def test_crossfade_j_l_and_tracks_with_loop_fades_and_points(self) -> None:
        with golden_workdir(golden_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            self.assert_same_pcm(workdir, document, validation, (0.0, 1.6, 2.3))

    def test_ducking_on_the_music_track(self) -> None:
        with golden_workdir(ducking_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            validation["_ducking_speech"] = [(0.5, 1.0), (2.0, 2.5)]
            self.assert_same_pcm(workdir, document, validation, (0.0, 1.6))

    def test_many_cuts_of_one_source_with_decode_windows(self) -> None:
        with live_workdir() as workdir:
            create_gop_source(workdir / "sources" / "main.mp4")
            document, validation = load(workdir, many_cuts_plan())
            graph = build_review_audio_graph(document, validation, 0.0)
            self.assertGreaterEqual(len(re.findall(r"\[\d+:a:0\]", graph.filter_complex)), 30)
            self.assert_same_pcm(workdir, document, validation, (0.0, 3.3, 17.1))

    def test_execution_uses_blocks_but_graph_and_cache_key_stay_as_before(self) -> None:
        """`prepare_review_audio` executa em blocos; `build_review_audio_graph` e `review_audio_key` não mudam."""

        with golden_workdir(golden_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            original = build_review_audio_graph(document, validation, 0.0)
            self.assertNotIn("asetnsamples", original.filter_complex)
            render = live.prepare_review_audio(workdir, document, validation, 0.0)
            self.assertEqual(render.graph, batched_audio_inputs(original))
            key = live.review_audio_key(workdir, document, validation)
            # Sem o estágio de blocos a chave é a mesma: o áudio persistido e o `.gain` de antes continuam válidos.
            with mock.patch.object(live, "batched_audio_inputs", side_effect=lambda graph: graph):
                self.assertEqual(live.review_audio_key(workdir, document, validation), key)
                self.assertEqual(live.prepare_review_audio(workdir, document, validation, 0.0).graph, original)
