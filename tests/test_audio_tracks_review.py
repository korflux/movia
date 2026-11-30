"""Testes da revisão com `audio_tracks[]` (phase 17, passo 4: A9 e A10).

A9: o áudio da revisão desde T (`build_review_audio_graph` e `build_ffmpeg_graph` com `time_window`, o mesmo grafo do
stream ao vivo) é o trecho `[T, fim]` do áudio da full, amostra a amostra, com T no meio de um fade e entre dois pontos
de ganho, sem limiter e sem normalização (decisão 10). A10: mudar um campo audível de uma trilha troca a chave do áudio
persistido (`live.review_audio_key`, que o `.gain` também usa), e plano sem trilhas mantém a chave de antes. O vídeo ao
vivo (`live._without_audio`) deixa as trilhas fora. FFmpeg real e fontes geradas; nada do projeto é simulado.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import unittest

from editor import dependencies
from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import FfmpegGraph, build_ffmpeg_graph, build_review_audio_graph
from editor.render.windows import TimeWindow
from tests.support import require_tools
from tests.test_audio_tracks_render import plan, segment, tone_track, workdir_with
from tests.test_decode_windows import graph_arguments


SAMPLE_RATE = 48_000
FRAME_BYTES = 8  # f32le estéreo
POINTS = [{"t_s": 1, "gain_db": 0}, {"t_s": 3, "gain_db": -12}, {"t_s": 5, "gain_db": -3}]
"""Pontos de ganho da trilha de 6 s: três pontos, então dois trechos lineares em dB entre eles."""


def audio_pcm(workdir: Path, graph: FfmpegGraph, validation: dict[str, object]) -> bytes:
    """Executa o grafo com as entradas reais do render e devolve só o áudio em PCM f32 estéreo.

    O vídeo do grafo (quando há) vai para um destino nulo: o FFmpeg exige que toda saída rotulada seja mapeada.
    """

    filter_option = dependencies.ffmpeg_filter_option()
    arguments = graph_arguments(graph, validation)  # type: ignore[arg-type]
    script = workdir / "filter-audio.txt"
    script.write_text(graph.filter_complex, encoding="utf-8")
    command = ["ffmpeg", *arguments[: arguments.index(filter_option)], filter_option, str(script)]
    command += ["-map", f"[{graph.audio_label}]", "-f", "f32le", "-"]
    if graph.video_label:
        command += ["-map", f"[{graph.video_label}]", "-f", "null", "-"]
    result = subprocess.run(command, capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def full_pcm(workdir: Path, document: dict[str, object], validation: dict[str, object]) -> bytes:
    """Áudio da full: o grafo de `render full` (`build_ffmpeg_graph` com janelas de decode, sem `time_window`), em PCM f32.

    É a referência do A9. Não é o grafo da revisão em T=0: a full abre as fontes de vídeo e tem outros índices `[N:a]`.
    """

    graph = build_ffmpeg_graph(document, validation, canvas_width=160, canvas_height=90, windows=True)  # type: ignore[arg-type]
    return audio_pcm(workdir, graph, validation)


def tracks_plan() -> dict[str, object]:
    """Timeline de 8 s sem áudio de segmento e duas trilhas: uma com fades e pontos, outra com `loop` e pontos."""

    return plan(
        [segment("cut", 0, 8, "mute")],
        [
            tone_track(1, 7, role="music", fade_in_s=2, fade_out_s=2, gain_points=POINTS),
            tone_track(0, 8, role="effect", in_s=8, loop=True, gain_db=-6, fade_in_s=1,
                       gain_points=[{"t_s": 2, "gain_db": 0}, {"t_s": 6, "gain_db": -9}]),
        ],
    )


class AudioTracksReviewTests(unittest.TestCase):
    """Revisão desde T com trilhas, comparada amostra a amostra com a full."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe."""

        require_tools("ffmpeg", "ffprobe")

    def test_a9_a_revisao_desde_t_e_o_trecho_da_full_no_meio_de_fade_e_entre_pontos(self) -> None:
        """A9: do instante T até o fim, o PCM do áudio da revisão (`build_review_audio_graph`) é idêntico ao da full (`build_ffmpeg_graph` sem janela de tempo)."""

        with workdir_with(tracks_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            full = full_pcm(workdir, document, validation)
            self.assertGreater(len(full), 8 * SAMPLE_RATE * FRAME_BYTES - 1000)
            # 0,48 antes das trilhas; 2,32 no fade-in e entre os pontos 1 e 3; 4,12 entre 3 e 5; 6,0 no fade-out e
            # depois do último ponto; 7,0 no fim da primeira trilha (a segunda, com loop, segue).
            for start in (0.48, 2.32, 4.12, 6.0, 7.0):
                with self.subTest(start_s=start):
                    shifted = audio_pcm(workdir, build_review_audio_graph(document, validation, start), validation)
                    tail = full[int(round(start * SAMPLE_RATE)) * FRAME_BYTES:]
                    self.assertEqual(len(shifted), len(tail))
                    self.assertEqual(shifted, tail)

    def test_a9_o_grafo_do_stream_ao_vivo_com_time_window_tem_o_mesmo_audio(self) -> None:
        """A9: `build_ffmpeg_graph` com `time_window` (o grafo do stream) entrega o mesmo PCM da full desde T."""

        with workdir_with(tracks_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            full = full_pcm(workdir, document, validation)
            for start in (2.32, 6.0):
                with self.subTest(start_s=start):
                    graph = build_ffmpeg_graph(
                        document, validation, canvas_width=160, canvas_height=90, windows=True,
                        time_window=TimeWindow(start),
                    )
                    shifted = audio_pcm(workdir, graph, validation)
                    self.assertEqual(shifted, full[int(round(start * SAMPLE_RATE)) * FRAME_BYTES:])

    def test_a9_o_video_ao_vivo_deixa_as_trilhas_fora(self) -> None:
        """A9 (consumidores de vídeo): `live._without_audio` tira `audio_tracks`, e o grafo do vídeo não abre a fonte da trilha."""

        with workdir_with(tracks_plan()) as workdir:
            document, validation = load_validated_plan(workdir)
            silent = live._without_audio(document)
            video = live.prepare_live(workdir, document, validation, 2.0, "full", audio=False)
            with_audio = live.prepare_live(workdir, document, validation, 2.0, "full", audio=True)

        self.assertNotIn("audio_tracks", silent)
        self.assertIsNone(video.graph.audio_label)
        self.assertNotIn("tone", video.graph.input_source_ids)
        self.assertIsNotNone(with_audio.graph.audio_label)
        self.assertIn("tone", with_audio.graph.input_source_ids)

    def test_a10_mudar_um_campo_audivel_da_trilha_troca_a_chave_do_audio(self) -> None:
        """A10: ganho, posição, recorte, fades, pontos e `loop` da trilha trocam `review_audio_key`; a mesma trilha repete a chave."""

        changes = {
            "gain_db": -3,
            "start_s": 1.5,
            "end_s": 6.5,
            "in_s": 0.5,
            "fade_in_s": 1.5,
            "fade_out_s": 1.5,
            "gain_points": [{"t_s": 1, "gain_db": -1}],
            "loop": True,
        }
        with workdir_with(tracks_plan()) as workdir:
            base_document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document, validation = load_validated_plan(workdir)
            base_key = live.review_audio_key(workdir, document, validation)
            self.assertIsNotNone(base_key)
            self.assertEqual(live.review_audio_key(workdir, document, validation), base_key)
            for field, value in changes.items():
                with self.subTest(field=field):
                    changed = copy.deepcopy(base_document)
                    changed["audio_tracks"][0][field] = value  # type: ignore[index]
                    (workdir / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
                    changed_document, changed_validation = load_validated_plan(workdir)
                    self.assertNotEqual(live.review_audio_key(workdir, changed_document, changed_validation), base_key)

    def test_a10_plano_sem_trilhas_mantem_a_chave_e_a_trilha_sob_mute_conta_como_audio(self) -> None:
        """A10: sem `audio_tracks` a chave segue a de antes (sem trilhas e todos os segmentos `mute` não tem áudio); com trilha tem."""

        silent = plan([segment("cut", 0, 4, "mute")], [])
        del silent["audio_tracks"]
        with workdir_with(silent) as workdir:
            document, validation = load_validated_plan(workdir)
            self.assertIsNone(live.review_audio_key(workdir, document, validation))
            (workdir / "plan.json").write_text(json.dumps(plan([segment("cut", 0, 4, "mute")], [tone_track(0, 4)])), encoding="utf-8")
            document, validation = load_validated_plan(workdir)
            self.assertIsNotNone(live.review_audio_key(workdir, document, validation))


if __name__ == "__main__":
    unittest.main()
