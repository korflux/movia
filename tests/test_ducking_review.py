"""Testes da revisão com ducking (phase 19, passo 5: A10, A12 e a interface).

A10: o áudio da revisão desde T (`build_review_audio_graph` e `build_ffmpeg_graph` com `time_window`, o mesmo grafo do
stream ao vivo) é o trecho `[T, fim]` da full, amostra a amostra, com T no meio de uma descida e de uma subida do ducking,
num plano sem limiter e sem normalização (decisão 7). A12: mudar um campo do ducking, ou a fala da análise, troca a chave do
áudio persistido (`live.review_audio_key`, que o `.gain` também usa), e a chave do vídeo (`live.review_window_key`) e o vídeo
ao vivo não mudam. A interface (`PlanState`) carrega a fala com a validação, mostra `ANALYSIS_REQUIRED`/`ANALYSIS_STALE` como
erro do plano mantendo a versão anterior e revalida quando a análise é publicada. FFmpeg real e fontes geradas; nada do
projeto é simulado.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from editor.analysis.audio import analyze_audio
from editor.plan.validation import attach_ducking_speech, load_validated_plan
from editor.render import live
from editor.render.ffmpeg_graph import build_ffmpeg_graph, build_review_audio_graph
from editor.render.windows import TimeWindow
from editor.ui.state import PlanState
from tests.support import require_tools
from tests.test_audio_tracks_review import FRAME_BYTES, SAMPLE_RATE, audio_pcm, full_pcm
from tests.test_ducking_render import SOURCE_SECONDS, plan_document, workdir_with


# Fala de 1 a 3 s (`gate`), attack de 1 s e release de 1,5 s: a descida vai de 1,0 a 2,0 s e a subida de 3,0 a 4,5 s.
DUCKING = {"reduction_db": -18, "attack_s": 1.0, "release_s": 1.5}
GATE = "between(t,1,3)"


def loaded(workdir: Path) -> tuple[dict[str, object], dict[str, object]]:
    """Documento e validação do plano do trabalho, com a fala do ducking carregada da análise publicada."""

    document, validation = load_validated_plan(workdir)
    attach_ducking_speech(workdir, document, validation)
    return document, validation


class DuckingReviewTests(unittest.TestCase):
    """Revisão desde T com ducking, comparada amostra a amostra com a full, e as chaves de cache."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def test_a10_a_revisao_desde_t_e_o_trecho_da_full_no_meio_de_descida_e_subida(self) -> None:
        """A10: do instante T até o fim, o PCM do áudio da revisão é idêntico ao da full, com T em descida, subida e fora da grade."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            document, validation = loaded(workdir)
            full = full_pcm(workdir, document, validation)
            self.assertGreater(len(full), int(SOURCE_SECONDS * SAMPLE_RATE) * FRAME_BYTES - 1000)
            # 1,5 no meio da descida; 3,7 no meio da subida; 2,3456789 fora da grade de amostras e de quadros; 0,48 antes da fala.
            for start in (1.5, 3.7, 2.3456789, 0.48):
                with self.subTest(start_s=start):
                    shifted = audio_pcm(workdir, build_review_audio_graph(document, validation, start), validation)
                    tail = full[int(round(start * SAMPLE_RATE)) * FRAME_BYTES:]
                    self.assertEqual(len(shifted), len(tail))
                    self.assertEqual(shifted, tail)

    def test_a10_o_grafo_do_stream_ao_vivo_com_time_window_tem_o_mesmo_audio(self) -> None:
        """A10: `build_ffmpeg_graph` com `time_window` (o grafo do stream) entrega o mesmo PCM da full desde T."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            document, validation = loaded(workdir)
            full = full_pcm(workdir, document, validation)
            for start in (1.5, 3.7):
                with self.subTest(start_s=start):
                    graph = build_ffmpeg_graph(
                        document, validation, canvas_width=160, canvas_height=90, windows=True, time_window=TimeWindow(start)
                    )
                    self.assertEqual(audio_pcm(workdir, graph, validation), full[int(round(start * SAMPLE_RATE)) * FRAME_BYTES:])

    def test_a12_campo_do_ducking_troca_a_chave_do_audio_e_nao_a_do_video(self) -> None:
        """A12: cada campo do ducking (e ligá-lo) troca `review_audio_key`; `review_window_key` e o vídeo ao vivo ficam iguais."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            base = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            document, validation = loaded(workdir)
            audio_key = live.review_audio_key(workdir, document, validation)
            video_key = live.review_window_key(workdir, document, validation, 0, 25, "full")
            self.assertEqual(live.review_audio_key(workdir, document, validation), audio_key)
            changes = {
                "reduction_db": {**DUCKING, "reduction_db": -12},
                "attack_s": {**DUCKING, "attack_s": 0.5},
                "release_s": {**DUCKING, "release_s": 1.0},
                "desligado": False,
            }
            for name, ducking in changes.items():
                with self.subTest(campo=name):
                    changed = copy.deepcopy(base)
                    changed["audio_processing"]["ducking"] = ducking  # type: ignore[index]
                    (workdir / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
                    changed_document, changed_validation = loaded(workdir)
                    self.assertNotEqual(live.review_audio_key(workdir, changed_document, changed_validation), audio_key)
                    self.assertEqual(live.review_window_key(workdir, changed_document, changed_validation, 0, 25, "full"), video_key)
            video = live.prepare_live(workdir, document, validation, 2.0, "full", audio=False)
            self.assertNotIn("aeval", video.graph.filter_complex)

    def test_a12_a_fala_da_analise_troca_a_chave_do_audio(self) -> None:
        """A12: refazer a análise de uma fonte com outra fala muda a curva do grafo e, com ela, a chave do áudio."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            document, validation = loaded(workdir)
            audio_key = live.review_audio_key(workdir, document, validation)
            artifact = workdir / "analysis" / "audio" / "voice.json"
            published = json.loads(artifact.read_text(encoding="utf-8"))
            published["audio"]["silence"] = [{"start_s": 0.0, "end_s": 0.5, "duration_s": 0.5}]
            artifact.write_text(json.dumps(published), encoding="utf-8")
            document, validation = loaded(workdir)
            self.assertNotEqual(live.review_audio_key(workdir, document, validation), audio_key)

    def test_sem_ducking_o_grafo_de_audio_da_revisao_e_o_mesmo(self) -> None:
        """Plano com `ducking: false` e plano sem o campo geram o mesmo `filter_complex` de áudio da revisão (a chave do áudio sai desse grafo)."""

        document_off = plan_document(ducking=False)
        document_absent = plan_document(ducking=False)
        del document_absent["audio_processing"]
        keys = []
        for document in (document_off, document_absent):
            with workdir_with(document, gate=GATE) as workdir:
                loaded_document, validation = load_validated_plan(workdir)
                graph = build_review_audio_graph(loaded_document, validation, 0.0)
                keys.append(graph.filter_complex)
        self.assertEqual(keys[0], keys[1])


class DuckingInterfaceTests(unittest.TestCase):
    """`PlanState`: a validação da interface carrega a fala e trata a análise como a CLI."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def test_a_validacao_da_interface_carrega_a_fala(self) -> None:
        """Com a análise publicada, o instantâneo da interface traz `_ducking_speech` (o grafo da revisão o exige)."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            state = PlanState(workdir)
            state.refresh()
            snapshot = state.read().snapshot
            self.assertIsNotNone(snapshot)
            speech = snapshot.validation["_ducking_speech"]  # type: ignore[union-attr]
            self.assertEqual(len(speech), 1)
            self.assertAlmostEqual(speech[0][0], 1.0, delta=0.05)
            self.assertAlmostEqual(speech[0][1], 3.0, delta=0.05)

    def test_analise_ausente_vira_erro_do_plano_e_a_publicacao_revalida(self) -> None:
        """Sem a análise a página mostra `ANALYSIS_REQUIRED` e, ao publicá-la, a vigia revalida sozinha, sem o plano mudar."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            artifact = workdir / "analysis" / "audio" / "voice.json"
            saved = artifact.read_bytes()
            artifact.unlink()
            state = PlanState(workdir)
            state.refresh()
            reading = state.read()
            self.assertIsNone(reading.snapshot)
            self.assertEqual(reading.error["code"], "ANALYSIS_REQUIRED")  # type: ignore[index]
            artifact.write_bytes(saved)
            state.refresh()
            state.refresh()
            self.assertIsNotNone(state.read().snapshot)
            self.assertIsNone(state.read().error)

    def test_analise_de_outra_fonte_mantem_a_versao_anterior_com_o_erro(self) -> None:
        """Análise que deixa de ser da fonte dá `ANALYSIS_STALE` e a versão válida anterior continua, marcada com o erro."""

        with workdir_with(plan_document(ducking=DUCKING), gate=GATE) as workdir:
            state = PlanState(workdir)
            state.refresh()
            previous = state.read().snapshot
            self.assertIsNotNone(previous)
            artifact = workdir / "analysis" / "audio" / "voice.json"
            published = json.loads(artifact.read_text(encoding="utf-8"))
            published["source"]["size_bytes"] += 1
            artifact.write_text(json.dumps(published), encoding="utf-8")
            state.refresh()
            state.refresh()
            reading = state.read()
            self.assertEqual(reading.error["code"], "ANALYSIS_STALE")  # type: ignore[index]
            self.assertIs(reading.snapshot, previous)

    def test_sem_ducking_a_interface_nao_le_a_analise(self) -> None:
        """Plano sem ducking carrega sem `analysis/` e sem `_ducking_speech`."""

        with workdir_with(plan_document(ducking=False), gate=GATE) as workdir:
            for child in (workdir / "analysis" / "audio").iterdir():
                child.unlink()
            state = PlanState(workdir)
            state.refresh()
            snapshot = state.read().snapshot
            self.assertIsNotNone(snapshot)
            self.assertNotIn("_ducking_speech", snapshot.validation)  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main()
