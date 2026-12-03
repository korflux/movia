"""Testes do ganho estático de normalização em malha fechada (phase 15, passo 1: A1, A4, A10, A12 e A25).

Duas camadas: a regra da malha (`solve_gain`) provada sobre respostas sintéticas, sem FFmpeg, e a full real, medida de
fora com o mesmo `ebur128` a 192 kHz que o produto usa. O FFmpeg e o FFprobe são exigidos (`require_tools`), nada é pulado.
"""

from __future__ import annotations

import errno
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch
from uuid import uuid4

from editor import dependencies
from editor.analysis.audio import _parse_ebur128_report
from editor.plan.validation import load_validated_plan
from editor.render import live, loudness
from editor.render import preview as preview_module
from editor.render.ffmpeg_graph import (
    LIMITER_MARGIN_DB,
    SAMPLE_COUNT_TIMESTAMPS,
    _number,
    build_ffmpeg_graph,
    build_review_audio_graph,
    validated_audio_gain_db,
)
from editor.render.full import render_full
from editor.render.preview import render_preview
from editor.ui import review as ui_review
from tests.support import remove_tree, require_fixtures, require_tools, with_average_width_wrap, without_frame_grid, without_position_retiming
from tests.test_approval import remove_layers, write_legacy_approval
from tests.test_full_render import (
    PROJECT_ROOT,
    WORKFLOW_DIR,
    approve_workflow,
    audio_packets,
    audio_plan,
    copy_workflow,
    temporary_leftovers,
    create_audio_source,
    run_module,
    true_peak_dbfs,
    workspace_tempdir,
)
import tests.test_full_render as full_render_tests


DYNAMIC_AUDIO_SECONDS = 12
"""Duração da fonte com dinâmica: dois blocos de 3 s fortes e dois quase mudos (período de 6 s), com impulsos a cada 0,5 s."""

DYNAMIC_AUDIO_EXPRESSION = (
    "(0.008+0.07*lt(mod(t,6),3))*sin(2*PI*300*t)+0.04*(2*random(1)-1)*lt(mod(t,6),3)"
    "+0.6*(lt(mod(t,0.5),0.01))*(2*random(0)-1)"
)
"""Fonte com faixa dinâmica larga e impulsos de pico: o mix sai em torno de -21 LUFS e precisa de uns +10 dB para o alvo,
o que faz o limiter atuar nos impulsos e a resposta da sonoridade ao ganho deixar de ser linear (o caso da malha)."""

# Hashes SHA-256 do `filter_complex` da 2.6.0 (código do commit 3e39888) para o plano `workflow` com o processamento de
# áudio dado: nenhum, e só o limiter em -2 dBFS. A phase 15 não pode mudar nenhum deles (A10 e A12).
GOLDEN_2_6_0_FULL_NO_PROCESSING = "89f97c310f8a85142d3ccc0f6f9a776a08eff1e1554d54b231e10fe762dae46a"
GOLDEN_2_6_0_PREVIEW_NO_PROCESSING = "60d20f5373ab58f966b75b85058340a2b41347f74ac8195f289f8ad28113f669"
GOLDEN_2_6_0_REVIEW_AUDIO_NO_PROCESSING = "8c45118f7a072e007057bc1bd83020ba3efad688f80323d868dfd09ecbdc51c9"
GOLDEN_2_6_0_FULL_LIMITER_ONLY = "6b609e29415b5928a7ab6286cf26dbe6dae81440e0e16dacae52085ab4ec1ab2"
GOLDEN_2_6_0_REVIEW_AUDIO_LIMITER_ONLY = "5fe42b231ac4a3698a3ba786cdc967f83aa940b5de93d425ec0add4663b24eba"


def sha256(text: str) -> str:
    """SHA-256 em hexadecimal de um texto UTF-8 (o `filter_complex` inteiro)."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ebur128_metrics(path: Path) -> dict[str, float]:
    """Sonoridade integrada e pico real do áudio de um MP4, medidos de fora a 192 kHz com o analisador do produto."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-i", str(path),
            "-map", "0:a:0", "-af", "aresample=192000,ebur128=peak=true:framelog=quiet", "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return _parse_ebur128_report(result.stderr)


def render_full_payload(workdir: Path) -> dict[str, object]:
    """Aprova e renderiza a full pela CLI real; devolve o envelope de sucesso."""

    approve_workflow(workdir)
    result = run_module("render", "full", "--workdir", str(workdir.resolve()), "--json")
    if result.returncode != 0:
        raise AssertionError(f"full não publicada: {result.stderr}\n{result.stdout}")
    return json.loads(result.stdout)


class SolveGainTests(unittest.TestCase):
    """A regra da malha fechada sobre respostas sintéticas: convergência, limite de medições, pico e alvo inalcançável."""

    def test_a4_a_linear_response_converges_in_two_measurements(self) -> None:
        """Sem limiter a resposta é de 1 LU por dB: a primeira correção acerta e a malha para."""

        calls: list[float] = []

        def measure(gain: float) -> tuple[float, float]:
            calls.append(gain)
            return -23.4 + gain, -10.0 + gain

        result = loudness.solve_gain(measure, target_lufs=-16.0, peak_ceiling_dbfs=None)

        self.assertEqual(len(calls), 2)
        self.assertEqual(result.gain_db, 7.4)
        self.assertAlmostEqual(result.integrated_lufs, -16.0, places=6)
        self.assertTrue(result.within_tolerance)
        self.assertEqual(result.measurements, 2)

    def test_a4_a_concave_response_uses_the_observed_slope_and_stays_within_three_corrections(self) -> None:
        """Com o limiter a resposta é côncava (inclinação 0,3 acima do joelho): a inclinação observada fecha em 3 correções."""

        calls: list[float] = []

        def measure(gain: float) -> tuple[float, float]:
            calls.append(gain)
            raw = -23.4 + gain
            integrated = raw if raw <= -16.0 else -16.0 + 0.3 * (raw + 16.0)
            return integrated, -4.0

        result = loudness.solve_gain(measure, target_lufs=-14.0, peak_ceiling_dbfs=None)

        self.assertLessEqual(len(calls), 1 + loudness.MAX_CORRECTIONS)
        self.assertTrue(result.within_tolerance)
        self.assertAlmostEqual(result.integrated_lufs, -14.0, delta=loudness.TOLERANCE_LU)

    def test_a4_a_response_that_never_converges_stops_after_three_corrections(self) -> None:
        """O limite é duro: 1 medição mais 3 correções, mesmo que nenhuma chegue ao alvo.

        A medição é determinística por ganho (a malha não remede um ganho conhecido), então as correções são ganhos novos
        a cada passo e a sonoridade oscila 4 LU abaixo e acima do alvo: nunca fica a até 0,3 LU dele.
        """

        calls: list[float] = []

        def measure(gain: float) -> tuple[float, float]:
            calls.append(gain)
            return (-18.0 if len(calls) % 2 else -10.0), -10.0

        with patch.object(loudness, "_next_gain", side_effect=[1.0, 2.0, 3.0, 4.0]):
            result = loudness.solve_gain(measure, target_lufs=-14.0, peak_ceiling_dbfs=None)

        self.assertEqual(len(calls), 1 + loudness.MAX_CORRECTIONS)
        self.assertEqual(result.measurements, 1 + loudness.MAX_CORRECTIONS)

    def test_an_unreachable_target_returns_the_best_measured_result_without_failing(self) -> None:
        """Alvo acima do platô do limiter: sai o melhor medido, com o menor ganho do platô, e `within_tolerance` falso."""

        def measure(gain: float) -> tuple[float, float]:
            raw = -23.4 + gain
            return (raw if raw <= -12.0 else -12.0), -4.0

        result = loudness.solve_gain(measure, target_lufs=-9.0, peak_ceiling_dbfs=None)

        self.assertFalse(result.within_tolerance)
        self.assertEqual(result.integrated_lufs, -12.0)
        self.assertEqual(result.measurements, 3)
        self.assertEqual(result.gain_db, 14.4)

    def test_without_limiter_the_gain_is_capped_so_the_measured_peak_stays_at_the_ceiling(self) -> None:
        """Sem limiter o pico acompanha o ganho: o alvo que o estouraria fica abaixo dele, com o pico no teto ou abaixo."""

        def measure(gain: float) -> tuple[float, float]:
            return -19.0 + gain, 0.0 + gain

        result = loudness.solve_gain(
            measure, target_lufs=-14.0, peak_ceiling_dbfs=loudness.NO_LIMITER_PEAK_CEILING_DBFS
        )

        self.assertLessEqual(result.true_peak_dbfs, loudness.NO_LIMITER_PEAK_CEILING_DBFS)
        self.assertFalse(result.within_tolerance)
        self.assertLess(result.integrated_lufs, -14.0 - loudness.TOLERANCE_LU)

    def test_without_limiter_a_target_that_fits_is_reached(self) -> None:
        """Com folga de pico a malha chega ao alvo normalmente."""

        result = loudness.solve_gain(
            lambda gain: (-30.0 + gain, -20.0 + gain),
            target_lufs=-16.0,
            peak_ceiling_dbfs=loudness.NO_LIMITER_PEAK_CEILING_DBFS,
        )

        self.assertTrue(result.within_tolerance)
        self.assertEqual(result.integrated_lufs, -16.0)
        self.assertEqual(result.gain_db, 14.0)

    def test_with_limiter_a_peak_under_the_ceiling_does_not_cap_the_gain(self) -> None:
        """Com limiter o pico preso abaixo do teto não limita o ganho: o alvo que cabe é alcançado (A1 com limiter)."""

        result = loudness.solve_gain(
            lambda gain: (-23.4 + gain, -3.0), target_lufs=-14.0, peak_ceiling_dbfs=-1.0, peak_follows_gain=False
        )

        self.assertTrue(result.within_tolerance)
        self.assertAlmostEqual(result.integrated_lufs, -14.0, delta=loudness.CONVERGED_LU)

    def test_with_limiter_a_peak_above_the_ceiling_at_high_gain_is_never_returned(self) -> None:
        """S04E44, alvo -9 e teto -2,5: o AAC passa do teto com o limiter muito empurrado; a malha devolve um ganho de pico válido."""

        def measure(gain: float) -> tuple[float, float]:
            integrated = min(-23.4 + gain, -12.3 + 0.02 * max(0.0, gain - 11.0))
            peak = -6.0 if gain <= 12.0 else -6.0 + 0.25 * (gain - 12.0)  # o excesso do AAC cresce com o ganho
            return integrated, peak

        result = loudness.solve_gain(measure, target_lufs=-9.0, peak_ceiling_dbfs=-2.5, peak_follows_gain=False)

        self.assertLessEqual(result.true_peak_dbfs, -2.5)
        self.assertFalse(result.within_tolerance)
        self.assertLessEqual(result.measurements, 1 + loudness.MAX_CORRECTIONS)

    def test_measure_gain_checks_the_aac_peak_against_the_limiter_ceiling(self) -> None:
        """`measure_gain` passa o teto do limiter (e `-1` sem limiter) à malha do AAC; a estimativa no PCM só usa o teto sem limiter.

        Com limiter a estimativa não tem teto (`None`): o `alimiter` segura o pico do PCM em `teto - LIMITER_MARGIN_DB`, e
        quem confere o pico do AAC é a malha do AAC.
        """

        seen: list[tuple[float | None, bool]] = []
        real = loudness.solve_gain

        def spy(measure, *, target_lufs, peak_ceiling_dbfs, peak_follows_gain, initial_gain_db=0.0):
            seen.append((peak_ceiling_dbfs, peak_follows_gain))
            return real(lambda gain: (-14.0, -20.0), target_lufs=target_lufs, peak_ceiling_dbfs=peak_ceiling_dbfs,
                        peak_follows_gain=peak_follows_gain, initial_gain_db=initial_gain_db)

        for limiter, ceiling, expected in ((True, -2.5, [(None, False), (-2.5, False)]),
                                           (False, -2.5, [(loudness.NO_LIMITER_PEAK_CEILING_DBFS, True)] * 2)):
            plan = audio_plan(2.0, normalize=True, target_lufs=-14.0, ceiling_dbfs=ceiling, limiter=limiter)
            validation = {"audio_processing": plan["audio_processing"]}
            seen.clear()
            with patch.object(loudness, "solve_gain", spy), \
                    patch.object(loudness, "render_mix", return_value=Path("nao-existe.wav")), \
                    patch.object(loudness, "measure_mix", return_value=(-14.0, -20.0)), \
                    patch.object(loudness, "measure_encoded_audio", return_value=(-14.0, -20.0)):
                loudness.measure_gain({}, validation, None)
            self.assertEqual(seen, expected)

    def test_measure_gain_starts_the_aac_loop_at_the_pcm_estimate_and_records_the_mix_once(self) -> None:
        """A estimativa no PCM decide o primeiro ganho do AAC; o mix é gravado uma vez e o resultado vem só do AAC.

        Com limiter a estimativa começa por uma passada do mix sem limiter em 0 dB, que dá o ganho de partida da malha com
        limiter, e nenhuma passada da estimativa mede o pico real.
        """

        plan = audio_plan(2.0, normalize=True, target_lufs=-14.0, ceiling_dbfs=-1.0, limiter=True)
        validation = {"audio_processing": plan["audio_processing"]}
        estimated: list[float] = []
        passes: list[tuple[bool, bool]] = []
        encoded: list[float] = []

        def pcm(validation, mix, gain_db, runner=None, *, true_peak=True):
            estimated.append(gain_db)
            passes.append((bool(validation["audio_processing"]["limiter"]["enabled"]), true_peak))
            return -30.0 + gain_db, -20.0 + gain_db

        def aac(validation, layout, mix, gain_db, runner=None):
            encoded.append(gain_db)
            return -30.5 + gain_db, -19.0 + gain_db

        with patch.object(loudness, "render_mix", return_value=Path("nao-existe.wav")) as recording, \
                patch.object(loudness, "measure_mix", pcm), patch.object(loudness, "measure_encoded_audio", aac):
            gain = loudness.measure_gain({}, validation, None)

        recording.assert_called_once()
        self.assertEqual(estimated, [0.0, 16.0])
        self.assertEqual(passes, [(False, False), (True, False)])
        self.assertEqual(encoded, [16.0, 16.5])
        self.assertEqual((gain.gain_db, gain.integrated_lufs, gain.measurements), (16.5, -14.0, 2))

    def test_measure_gain_without_audible_audio_is_none_without_measuring(self) -> None:
        """Sem áudio audível (`render_mix` devolve `None`) não há estimativa nem passada de AAC, e o ganho é `None`."""

        plan = audio_plan(2.0, normalize=True, target_lufs=-14.0, ceiling_dbfs=-1.0, limiter=True)
        validation = {"audio_processing": plan["audio_processing"]}
        with patch.object(loudness, "render_mix", return_value=None), \
                patch.object(loudness, "measure_mix") as estimating, \
                patch.object(loudness, "measure_encoded_audio") as encoding:
            self.assertIsNone(loudness.measure_gain({}, validation, None))
        estimating.assert_not_called()
        encoding.assert_not_called()

    def test_if_no_measurement_respects_the_peak_the_lowest_peak_is_returned(self) -> None:
        """Pico que passa do teto em todas as medições: sai a de menor pico e o resultado é marcado fora da tolerância."""

        result = loudness.solve_gain(
            lambda gain: (-14.0, 1.0 + 0.0 * gain), target_lufs=-14.0, peak_ceiling_dbfs=-1.0
        )

        self.assertFalse(result.within_tolerance)

    def test_a_gain_already_measured_is_never_measured_again(self) -> None:
        """A medição é determinística: a malha que voltaria a um ganho já medido para ali, com a mesma melhor medição.

        Sem limiter, o pico do AAC sobe aos saltos com o ganho (o caso da fonte com impulsos): a malha ia de -5,15 a -4,3 e
        -3,45 dB e voltava a -4,3, medindo de novo um ganho conhecido.
        """

        table = {-5.15: (-24.4, -2.0), -4.3: (-23.6, -2.0), -3.45: (-22.7, -0.3)}
        measured: list[float] = []

        def measure(gain: float) -> tuple[float, float]:
            measured.append(gain)
            return table[gain]

        with patch.object(loudness, "_next_gain", side_effect=[-4.3, -3.45, -4.3]):
            result = loudness.solve_gain(measure, target_lufs=-16.0, peak_ceiling_dbfs=-1.0, initial_gain_db=-5.15)

        self.assertEqual(measured, [-5.15, -4.3, -3.45])
        self.assertEqual((result.gain_db, result.measurements), (-4.3, 3))

    def test_the_estimate_without_true_peak_has_no_peak_filter_and_reads_only_the_loudness(self) -> None:
        """`measure_mix(true_peak=False)` mede com `ebur128` sem `peak=true` e devolve `PEAK_NOT_MEASURED` no pico."""

        plan = audio_plan(2.0, normalize=True, target_lufs=-14.0, ceiling_dbfs=-1.0, limiter=True)
        validation = {"audio_processing": plan["audio_processing"], "timeline": {"duration_seconds": 2.0}}
        report = "Summary:\n\n  Integrated loudness:\n    I:         -21.3 LUFS\n    Threshold: -31.4 LUFS\n"
        seen: list[list[str]] = []

        def runner(arguments, duration):
            seen.append(arguments)
            return report

        result = loudness.measure_mix(validation, Path("mix.wav"), 3.0, runner, true_peak=False)

        self.assertEqual(result, (-21.3, loudness.PEAK_NOT_MEASURED))
        graph = seen[0][seen[0].index("-filter_complex") + 1]
        self.assertIn("ebur128=framelog=quiet", graph)
        self.assertNotIn("peak=true", graph)

    def test_silence_is_not_chased(self) -> None:
        """Áudio mudo (sonoridade abaixo da porta absoluta) fica em 0 dB, com uma medição e fora da tolerância."""

        result = loudness.solve_gain(lambda gain: (-120.0, -120.0), target_lufs=-16.0, peak_ceiling_dbfs=None)

        self.assertEqual((result.gain_db, result.measurements), (0.0, 1))
        self.assertFalse(result.within_tolerance)

    def test_the_gain_never_leaves_the_filter_range(self) -> None:
        """Mesmo com alvo a dezenas de dB de distância o ganho medido fica na faixa de -30 a +30 dB do grafo."""

        result = loudness.solve_gain(
            lambda gain: (-60.0 + gain, -40.0 + gain), target_lufs=-5.0, peak_ceiling_dbfs=None
        )

        self.assertLessEqual(result.gain_db, 30.0)
        self.assertEqual(validated_audio_gain_db(result.gain_db), result.gain_db)

    def test_envelope_carries_the_measured_values_and_warns_only_outside_the_tolerance(self) -> None:
        """`data.audio.loudness` traz o medido; o aviso só existe fora de ±1 LU."""

        inside = loudness.LoudnessGain(2.5, -14.04, -3.04, -14.0, True, 2).envelope()
        outside = loudness.LoudnessGain(2.5, -17.0, -1.1, -14.0, False, 4).envelope()

        self.assertEqual(
            set(inside),
            {"target_lufs", "integrated_lufs", "true_peak_dbfs", "gain_db", "tolerance_lu", "within_tolerance"},
        )
        self.assertEqual(inside["integrated_lufs"], -14.0)
        self.assertTrue(inside["within_tolerance"])
        self.assertEqual(outside["warning"], "integrated_lufs_outside_tolerance")
        self.assertFalse(outside["within_tolerance"])


class PartialGainTests(unittest.TestCase):
    """Erro B (phase 19): as passadas de uma medição interrompida ficam num `.gain` parcial e a malha retoma sem refazê-las."""

    SAMPLES = [loudness.Measurement(0.0, -30.0, -20.0), loudness.Measurement(16.0, -14.0, -4.0)]

    def test_the_partial_record_round_trips_and_is_never_a_final_gain(self) -> None:
        """`decode_partial` devolve as passadas gravadas, e o `decode_gain` recusa o parcial (o áudio segue mudo)."""

        payload = loudness.encode_partial(self.SAMPLES)

        self.assertLessEqual(len(payload), loudness.GAIN_FILE_MAX_BYTES)
        self.assertEqual(loudness.decode_partial(payload), {0.0: (-30.0, -20.0), 16.0: (-14.0, -4.0)})
        self.assertIsNone(loudness.decode_gain(payload))

    def test_a_final_gain_is_not_a_partial_and_an_invalid_partial_is_refused(self) -> None:
        """Ganho final, conteúdo adulterado, fora de faixa, vazio ou além de 4 passadas não viram atalho de medição."""

        final = loudness.encode_gain(loudness.LoudnessGain(5.8, -16.0, -2.0, -16.0, True, 2))
        self.assertIsNone(loudness.decode_partial(final))
        record = json.loads(loudness.encode_partial(self.SAMPLES))
        too_many = {**record, "samples": [record["samples"][0]] * (loudness.MAX_CORRECTIONS + 2)}
        cases = {
            "gain fora da faixa": {**record, "samples": [{**record["samples"][0], "gain_db": 99}]},
            "texto": {**record, "samples": [{**record["samples"][0], "integrated_lufs": "-30"}]},
            "campo extra": {**record, "samples": [{**record["samples"][0], "extra": 1}]},
            "sem passadas": {**record, "samples": []},
            "passadas demais": too_many,
            "partial falso": {**record, "partial": False},
            "outra versão": {**record, "version": 2},
        }
        for name, content in cases.items():
            with self.subTest(caso=name):
                self.assertIsNone(loudness.decode_partial(json.dumps(content).encode()))
        self.assertIsNone(loudness.decode_partial(b"{" + b" " * loudness.GAIN_FILE_MAX_BYTES))
        self.assertIsNone(loudness.decode_partial(b"nao e json"))

    def test_measure_gain_resumes_from_the_saved_passes_with_the_same_total_and_result(self) -> None:
        """Com a primeira passada do AAC guardada, a malha mede só a segunda e devolve o mesmo ganho e o mesmo total.

        A primeira passada guardada é o ponto de partida: a retomada não refaz a estimativa no PCM, e sem passada faltando
        nem grava o mix.
        """

        plan = audio_plan(2.0, normalize=True, target_lufs=-14.0, ceiling_dbfs=-1.0, limiter=True)
        validation = {"audio_processing": plan["audio_processing"]}

        def run(resume):
            """Estimativa linear de 1 LU por dB e AAC 0,5 LU abaixo dela; devolve `(ganho, AAC medidos, guardadas, mixes)`."""
            measured: list[float] = []
            saved: list[list[loudness.Measurement]] = []

            def pcm(validation, mix, gain_db, runner=None, *, true_peak=True):
                return -30.0 + gain_db, -20.0 + gain_db

            def aac(validation, layout, mix, gain_db, runner=None):
                measured.append(gain_db)
                return -30.5 + gain_db, -19.0 + gain_db

            with patch.object(loudness, "render_mix", return_value=Path("nao-existe.wav")) as recording,                     patch.object(loudness, "measure_mix", pcm), patch.object(loudness, "measure_encoded_audio", aac):
                gain = loudness.measure_gain({}, validation, None, resume=resume, on_measure=saved.append)
            return gain, measured, saved, recording.call_count

        whole, whole_measured, whole_saved, _ = run(None)
        self.assertEqual(whole_measured, [16.0, 16.5])
        self.assertEqual(len(whole_saved), 2)

        resumed, resumed_measured, resumed_saved, _ = run({16.0: (-14.5, -3.0)})
        self.assertEqual(resumed_measured, [16.5], "a passada guardada foi medida de novo")
        self.assertEqual(resumed, whole)
        self.assertEqual(resumed.measurements, whole.measurements)
        self.assertEqual([[item.gain_db for item in group] for group in resumed_saved], [[16.0, 16.5]])

        complete, complete_measured, complete_saved, mixes = run({16.0: (-14.5, -3.0), 16.5: (-14.0, -2.5)})
        self.assertEqual((complete_measured, complete_saved, mixes), ([], [], 0))
        self.assertEqual(complete.gain_db, whole.gain_db)


class GainFilterTests(unittest.TestCase):
    """O grafo: o ganho entra como `volume` antes do limiter, o `loudnorm` saiu e o que não normaliza fica como na 2.6.0."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg, FFprobe e as fontes do plano `workflow`."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_DIR / "plan.json", WORKFLOW_DIR / "sources")

    def workflow(self, processing: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
        """Plano e validação do `workflow` com o `audio_processing` dado, numa cópia descartável."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            plan["audio_processing"] = processing
            (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            return load_validated_plan(workdir)

    NO_PROCESSING = {
        "normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": False, "ceiling_dbfs": -1},
        "ducking": False,
    }
    LIMITER_ONLY = {
        "normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -2},
        "ducking": False,
    }

    def test_a10_without_normalization_or_limiter_the_audio_graph_is_the_2_6_0_one_byte_by_byte(self) -> None:
        """A10: plano sem `normalize_loudness` e sem limiter: full, preview e revisão idênticas à 2.6.0, mesmo com ganho dado."""

        document, validation = self.workflow(self.NO_PROCESSING)

        for gain in (None, 7.5):
            full = build_ffmpeg_graph(document, validation, canvas_width=320, canvas_height=180, audio_gain_db=gain)
            preview = build_ffmpeg_graph(document, validation, canvas_width=176, canvas_height=99, audio_gain_db=gain)
            review = build_review_audio_graph(document, validation, 0.0, audio_gain_db=gain)
            # Comparados sem o timestamp refeito no posicionamento da 2.16.1 (`without_position_retiming`) e com a quebra
            # de "Paraty" de antes da 2.17.0 (`with_average_width_wrap`), e a full e a preview sem a grade de quadros do plano da
            # 2.25.0 (`without_frame_grid`), as únicas mudanças de texto desde a 2.6.0.
            self.assertEqual(sha256(with_average_width_wrap(without_position_retiming(without_frame_grid(full.filter_complex)))), GOLDEN_2_6_0_FULL_NO_PROCESSING)
            self.assertEqual(sha256(with_average_width_wrap(without_position_retiming(without_frame_grid(preview.filter_complex)))), GOLDEN_2_6_0_PREVIEW_NO_PROCESSING)
            self.assertEqual(sha256(with_average_width_wrap(without_position_retiming(review.filter_complex))), GOLDEN_2_6_0_REVIEW_AUDIO_NO_PROCESSING)
            # O `volume` por faixa (gain_db do plano) fica; depois do mix global nenhum filtro de processamento entra.
            self.assertTrue(full.filter_complex.endswith("[aglobal]"))
            for token in ("loudnorm", "alimiter", "asetpts=round"):
                self.assertNotIn(token, without_position_retiming(without_frame_grid(full.filter_complex)))

    def test_a12_the_limiter_without_normalization_is_the_2_6_0_chain(self) -> None:
        """A12 (preservação): só com limiter, a cadeia é a da RENDER-07, byte a byte, e o ganho dado é ignorado."""

        document, validation = self.workflow(self.LIMITER_ONLY)

        for gain in (None, 7.5):
            full = build_ffmpeg_graph(document, validation, canvas_width=320, canvas_height=180, audio_gain_db=gain)
            review = build_review_audio_graph(document, validation, 0.0, audio_gain_db=gain)
            self.assertEqual(sha256(with_average_width_wrap(without_position_retiming(without_frame_grid(full.filter_complex)))), GOLDEN_2_6_0_FULL_LIMITER_ONLY)
            self.assertEqual(sha256(with_average_width_wrap(without_position_retiming(review.filter_complex))), GOLDEN_2_6_0_REVIEW_AUDIO_LIMITER_ONLY)

    def test_a12_the_gain_enters_before_the_limiter_which_keeps_margin_oversampling_and_timestamps(self) -> None:
        """A12: `volume` único antes do limiter; o limiter segue em `teto - 4 dB`, sobreamostrado e com `asetpts`."""

        processing = {
            "normalize_loudness": True, "target_lufs": -14, "limiter": {"enabled": True, "ceiling_dbfs": -2},
            "ducking": False,
        }
        document, validation = self.workflow(processing)

        graph = build_ffmpeg_graph(document, validation, canvas_width=320, canvas_height=180, audio_gain_db=7.25)
        limit = f"{10 ** ((-2.0 - LIMITER_MARGIN_DB) / 20):.6f}".rstrip("0")

        self.assertEqual(LIMITER_MARGIN_DB, 4.0)
        self.assertNotIn("loudnorm", graph.filter_complex)
        self.assertEqual(graph.filter_complex.count("volume=7.25dB"), 1)
        self.assertIn(
            f"[anormalized]aresample=192000,alimiter=limit={limit}:level=0:latency=1,aresample=48000,"
            f"{SAMPLE_COUNT_TIMESTAMPS}[alimited]",
            graph.filter_complex,
        )
        self.assertLess(graph.filter_complex.index("volume=7.25dB"), graph.filter_complex.index("alimiter"))

    def test_without_limiter_the_normalized_chain_is_only_the_gain_and_the_sample_count_timestamps(self) -> None:
        """Sem limiter: `volume` e `asetpts`, nenhum `alimiter` nem `loudnorm`."""

        processing = {
            "normalize_loudness": True, "target_lufs": -14, "limiter": {"enabled": False, "ceiling_dbfs": -1},
            "ducking": False,
        }
        document, validation = self.workflow(processing)

        graph = build_review_audio_graph(document, validation, 0.0, audio_gain_db=-3.5)

        self.assertIn("volume=-3.5dB[anormalized]", graph.filter_complex)
        self.assertIn(f"[anormalized]{SAMPLE_COUNT_TIMESTAMPS}[aretimed]", graph.filter_complex)
        self.assertNotIn("alimiter", graph.filter_complex)

    def test_a_gain_outside_the_range_or_not_a_finite_number_never_becomes_a_filter(self) -> None:
        """Defesa do grafo: não número, infinito, NaN, booleano e fora de -30 a +30 dB levantam erro."""

        processing = {
            "normalize_loudness": True, "target_lufs": -14, "limiter": {"enabled": False, "ceiling_dbfs": -1},
            "ducking": False,
        }
        document, validation = self.workflow(processing)

        for bad in (float("inf"), float("-inf"), float("nan"), 30.01, -30.01, "3", True, [1]):
            with self.subTest(gain=bad), self.assertRaises(ValueError):
                build_review_audio_graph(document, validation, 0.0, audio_gain_db=bad)  # type: ignore[arg-type]
        for good in (-30.0, 0, 12.5, 30.0):
            with self.subTest(gain=good):
                build_review_audio_graph(document, validation, 0.0, audio_gain_db=good)


class DynamicSourceCase(unittest.TestCase):
    """Base dos casos com a fonte sintética de dinâmica larga, gerada uma vez por classe."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg e FFprobe e gera uma única fonte com dinâmica para os casos."""

        require_tools("ffmpeg", "ffprobe")
        cls.source_dir = PROJECT_ROOT / f"tmp-loudness-source-{uuid4().hex}"
        cls.source_dir.mkdir()
        cls.source = cls.source_dir / "dynamic.mp4"
        with patch.object(full_render_tests, "AUDIO_SOURCE_SECONDS", DYNAMIC_AUDIO_SECONDS):
            create_audio_source(cls.source, DYNAMIC_AUDIO_EXPRESSION)

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove a pasta da fonte sintética."""

        remove_tree(cls.source_dir)

    def prepare(self, workdir: Path, *, target: float, limiter: bool, ceiling: float = -1.0, normalize: bool = True) -> None:
        """Copia a fonte e grava o plano de um segmento com o processamento de áudio dado."""

        (workdir / "sources").mkdir()
        shutil.copy2(self.source, workdir / "sources" / "main.mp4")
        plan = audio_plan(
            float(DYNAMIC_AUDIO_SECONDS), normalize=normalize, target_lufs=target, ceiling_dbfs=ceiling, limiter=limiter
        )
        (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


class RecordedMixTests(DynamicSourceCase):
    """O mix gravado uma vez (`render_mix`) mais o ganho e o limiter (`audio_processing_graph`) dão o mesmo PCM do grafo inteiro.

    É a prova de que medir sobre o WAV gravado mede a full: com o mesmo PCM, o AAC (determinístico) também é o mesmo.
    """

    def prepare(self, workdir: Path, *, limiter: bool, tracks: bool) -> None:
        """Plano de um segmento sobre a fonte com dinâmica; com `tracks`, também uma trilha `music` com pontos de ganho."""

        (workdir / "sources").mkdir()
        shutil.copy2(self.source, workdir / "sources" / "main.mp4")
        plan = audio_plan(float(DYNAMIC_AUDIO_SECONDS), normalize=True, target_lufs=-14.0, ceiling_dbfs=-1.0,
                          limiter=limiter)
        if tracks:
            plan["audio_tracks"] = [{
                "source_id": "main", "role": "music", "start_s": 1, "end_s": 9, "gain_db": -6,
                "gain_points": [{"t_s": 1, "gain_db": -3}, {"t_s": 5, "gain_db": 2}],
            }]
        (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def processed_pcm(self, arguments: list[str]) -> str:
        """SHA-256 do PCM float que o comando dado entrega em `stdout`."""

        result = subprocess.run(["ffmpeg", *arguments, "-c:a", "pcm_f32le", "-f", "f32le", "-"], capture_output=True,
                                check=True)
        self.assertGreater(len(result.stdout), 0)
        return hashlib.sha256(result.stdout).hexdigest()

    def test_the_recorded_mix_with_gain_and_limiter_is_the_pcm_of_the_whole_graph(self) -> None:
        """Com e sem limiter, com e sem trilha de `aeval`: o PCM pelo WAV gravado é byte a byte o do grafo da full."""

        for limiter, tracks, gain in ((True, False, 9.5), (False, False, -2.25), (True, True, 12.0)):
            with self.subTest(limiter=limiter, tracks=tracks), workspace_tempdir() as workdir:
                self.prepare(workdir, limiter=limiter, tracks=tracks)
                document, validation = load_validated_plan(workdir)
                layout = preview_module.PreviewLayout(root=workdir, temporary=workdir / ".tmp",
                                                      destination=workdir / "preview.mp4")
                layout.temporary.mkdir(exist_ok=True)
                whole = build_review_audio_graph(document, validation, 0.0, audio_gain_db=gain)
                script = workdir / ".tmp" / "whole.txt"
                script.write_text(whole.filter_complex, encoding="utf-8")
                option = dependencies.ffmpeg_filter_option()
                command = preview_module._build_ffmpeg_arguments(
                    whole, validation["sources"], workdir / ".tmp" / "unused.mp4", filter_script=script,
                    duration_seconds=float(validation["timeline"]["duration_seconds"]), frame_rate=None,
                )
                direct = self.processed_pcm([*command[: command.index(option)], option, str(script),
                                             "-map", f"[{whole.audio_label}]"])
                mix = loudness.render_mix(document, validation, layout)
                try:
                    recorded = self.processed_pcm(
                        loudness._processing_arguments(mix, validation, gain, measured=False)[4:]
                    )
                finally:
                    mix.unlink()

                self.assertEqual(recorded, direct)


class FullLoudnessTests(DynamicSourceCase):
    """A full real: a sonoridade integrada medida de fora fica no alvo, o pico respeita o teto e o envelope informa."""

    def test_a1_the_full_integrated_loudness_is_within_one_lu_of_the_target_and_the_peak_at_the_ceiling(self) -> None:
        """A1: com `normalize_loudness` e limiter, alvo -14 e alvo -16: LUFS medida a até 1 LU e pico real no teto ou abaixo."""

        ceiling = -1.0
        for target in (-14.0, -16.0):
            with self.subTest(target_lufs=target), workspace_tempdir() as workdir:
                self.prepare(workdir, target=target, limiter=True, ceiling=ceiling)

                payload = render_full_payload(workdir)
                measured = ebur128_metrics(workdir / "full.mp4")

                # A tolerância é o literal 1.0 da spec (A1), não a constante do produto: a prova não depende do valor que ela confere.
                self.assertAlmostEqual(measured["integrated_lufs"], target, delta=1.0)
                self.assertLessEqual(measured["true_peak_dbfs"], ceiling)
                reported = payload["data"]["audio"]["loudness"]
                self.assertTrue(reported["within_tolerance"])
                self.assertNotIn("warning", reported)
                self.assertEqual(reported["target_lufs"], target)
                # O envelope informa o que a malha mediu; a full renderizada de fato sai com a mesma sonoridade.
                self.assertAlmostEqual(reported["integrated_lufs"], measured["integrated_lufs"], delta=0.2)

    def test_a3_a_target_the_limiter_cannot_reach_warns_in_the_real_envelope_and_the_file_peak_stays_under_the_ceiling(self) -> None:
        """A3: limiter ligado e alvo -9 (fora do alcance): o envelope real traz `within_tolerance` falso, o aviso e a LUFS medida, e o pico do arquivo fica no teto ou abaixo."""

        ceiling = -1.0
        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-9.0, limiter=True, ceiling=ceiling)

            payload = render_full_payload(workdir)
            measured = ebur128_metrics(workdir / "full.mp4")

            reported = payload["data"]["audio"]["loudness"]
            self.assertIs(reported["within_tolerance"], False)
            self.assertEqual(reported["warning"], "integrated_lufs_outside_tolerance")
            self.assertEqual(reported["target_lufs"], -9.0)
            self.assertLess(reported["integrated_lufs"], -9.0 - 1.0, "o alvo era alcançável: o teste não prova o aviso")
            # A LUFS do envelope é a que a malha mediu; o arquivo renderizado sai com a mesma.
            self.assertAlmostEqual(reported["integrated_lufs"], measured["integrated_lufs"], delta=0.2)
            self.assertLessEqual(measured["true_peak_dbfs"], ceiling)
            self.assertLessEqual(reported["true_peak_dbfs"], ceiling)

    def test_a4_a_real_full_measures_at_most_four_times(self) -> None:
        """A4: a malha aplica no máximo 3 correções depois da primeira medição, contadas na full real."""

        for target in (-14.0, -16.0):
            calls, counting = counting_measurements()
            mixes: list[int] = []
            original_mix = loudness.render_mix

            def counting_mix(*arguments, **options):
                mixes.append(1)
                return original_mix(*arguments, **options)

            with self.subTest(target_lufs=target), workspace_tempdir() as workdir:
                self.prepare(workdir, target=target, limiter=True)
                approve_workflow(workdir)
                with counting, patch.object(loudness, "render_mix", counting_mix):
                    render_full(workdir)

                self.assertGreaterEqual(len(calls), 1)
                self.assertLessEqual(len(calls), 1 + loudness.MAX_CORRECTIONS)
                self.assertEqual(len(mixes), 1, "o mix deveria ser gravado uma vez por medição")

    def test_a10_without_normalization_the_full_never_measures_and_the_envelope_has_no_loudness(self) -> None:
        """A10: sem `normalize_loudness` nenhuma medição roda e `data.audio` é o de antes, só com `present` e `codec`."""

        for limiter in (False, True):
            with self.subTest(limiter=limiter), workspace_tempdir() as workdir:
                self.prepare(workdir, target=-14.0, limiter=limiter, normalize=False)
                approve_workflow(workdir)
                with patch.object(loudness, "measure_encoded_audio") as measuring:
                    payload = render_full(workdir)

                measuring.assert_not_called()
                self.assertEqual(payload["audio"], {"present": True, "codec": "aac"})

    def test_a12_the_full_with_limiter_keeps_1024_sample_steps(self) -> None:
        """A12: com `normalize_loudness` e limiter, todo passo de `tfdt` (pts) do áudio da full vale 1.024 amostras."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-14.0, limiter=True, ceiling=-2.0)
            render_full_payload(workdir)

            pts = [item[0] for item in audio_packets(workdir / "full.mp4")]

            self.assertEqual({later - earlier for earlier, later in zip(pts, pts[1:])}, {1024})

    def test_a25_without_limiter_a_target_that_would_exceed_minus_one_dbfs_stays_below_it_and_warns(self) -> None:
        """A25: sem limiter, alvo que exigiria pico acima de -1 dBFS: pico real do AAC <= -1 e aviso de fora da tolerância."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-14.0, limiter=False)

            payload = render_full_payload(workdir)
            measured = ebur128_metrics(workdir / "full.mp4")

            self.assertLessEqual(measured["true_peak_dbfs"], loudness.NO_LIMITER_PEAK_CEILING_DBFS)
            self.assertLess(measured["integrated_lufs"], -14.0 - loudness.TOLERANCE_LU)
            reported = payload["data"]["audio"]["loudness"]
            self.assertFalse(reported["within_tolerance"])
            self.assertEqual(reported["warning"], "integrated_lufs_outside_tolerance")
            self.assertLessEqual(reported["true_peak_dbfs"], loudness.NO_LIMITER_PEAK_CEILING_DBFS)

    def test_a25_without_limiter_a_target_that_fits_is_reached_within_one_lu(self) -> None:
        """A25: sem limiter, alvo que cabe: LUFS integrada a até 1 LU, pico <= -1 dBFS e nenhum aviso."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-22.0, limiter=False)

            payload = render_full_payload(workdir)
            measured = ebur128_metrics(workdir / "full.mp4")

            self.assertAlmostEqual(measured["integrated_lufs"], -22.0, delta=loudness.TOLERANCE_LU)
            self.assertLessEqual(measured["true_peak_dbfs"], loudness.NO_LIMITER_PEAK_CEILING_DBFS)
            reported = payload["data"]["audio"]["loudness"]
            self.assertTrue(reported["within_tolerance"])
            self.assertNotIn("warning", reported)
            self.assertLessEqual(true_peak_dbfs(workdir / "full.mp4"), loudness.NO_LIMITER_PEAK_CEILING_DBFS)

    def test_a_timeline_without_audible_audio_has_no_loudness_field(self) -> None:
        """Com `normalize_loudness`, mas sem áudio audível na timeline, não há o que medir: nenhum campo `loudness`."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-14.0, limiter=True)
            plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            plan["segments"][0]["audio"] = {"mode": "mute", "tracks": []}
            (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

            payload = render_full_payload(workdir)

            self.assertNotIn("loudness", payload["data"]["audio"])

    def test_the_measurement_leaves_no_temporary_file_behind(self) -> None:
        """A passada de medição (AAC e script de filtro) sai de `.tmp` em sucesso."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-16.0, limiter=True)

            render_full_payload(workdir)

            self.assertEqual(temporary_leftovers(workdir), [])


def gain_files(workdir: Path) -> list[Path]:
    """Arquivos `.gain` do cache da revisão do trabalho."""

    cache = workdir / ".tmp" / ".review-cache"
    return sorted(cache.glob("*.gain")) if cache.is_dir() else []


def counting_measurements():
    """Contexto que conta as medições do FFmpeg (`measure_encoded_audio`) e as devolve numa lista de ganhos medidos."""

    calls: list[float] = []
    original = loudness.measure_encoded_audio

    def counting(validation, layout, mix, gain_db, runner=None):
        calls.append(gain_db)
        return original(validation, layout, mix, gain_db, runner)

    return calls, patch.object(loudness, "measure_encoded_audio", counting)


def retarget(workdir: Path, **changes: object) -> None:
    """Regrava o `audio_processing` do plano com os campos dados (`target_lufs`, `ceiling_dbfs`) e o aprova de novo."""

    plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    processing = plan["audio_processing"]
    if "target_lufs" in changes:
        processing["target_lufs"] = changes["target_lufs"]
    if "ceiling_dbfs" in changes:
        processing["limiter"]["ceiling_dbfs"] = changes["ceiling_dbfs"]
    if "track_gain_db" in changes:
        plan["segments"][0]["audio"]["tracks"][0]["gain_db"] = changes["track_gain_db"]
    (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    approve_workflow(workdir)


class GainCacheTests(DynamicSourceCase):
    """D5: o ganho medido fica no cache da revisão, igual em todos os grafos, validado ao ler e descartável."""

    def ready(self, workdir: Path, *, target: float = -14.0) -> dict[str, object]:
        """Prepara o plano com limiter, aprova e renderiza a full; devolve o envelope de dados."""

        self.prepare(workdir, target=target, limiter=True)
        approve_workflow(workdir)
        return render_full(workdir)

    def test_a5_the_full_the_preview_the_review_audio_and_the_persisted_audio_apply_the_same_gain(self) -> None:
        """A5: o `volume` do ganho aparece uma vez, com o mesmo valor, nos grafos da full, da preview, do cursor e do persistido."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-14.0, limiter=True)
            approve_workflow(workdir)
            graphs: list[str] = []
            original = preview_module._render_with_fallback

            def capture(attempts, *arguments, **keywords):
                graphs.append(attempts[0][0].filter_complex)
                return original(attempts, *arguments, **keywords)

            with patch.object(preview_module, "_render_with_fallback", capture):
                payload = render_full(workdir)
                render_preview(workdir)
            gain = payload["audio"]["loudness"]["gain_db"]
            document, validation = load_validated_plan(workdir)
            cursor = live.prepare_review_audio(workdir, document, validation, 5.0, gain).graph.filter_complex
            persisted = live.prepare_review_audio(workdir, document, validation, 0.0, gain).graph.filter_complex
            expected = f"[aglobal]volume={_number(gain)}dB[anormalized]"

            self.assertNotEqual(gain, 0.0)
            self.assertEqual(len(graphs), 2)
            for name, text in (("full", graphs[0]), ("preview", graphs[1]), ("cursor", cursor), ("persistido", persisted)):
                with self.subTest(grafo=name):
                    self.assertEqual(text.count(expected), 1)
                    self.assertNotIn("loudnorm", text)

    def test_a6_a_cached_gain_is_reused_by_the_full_and_the_preview_without_measuring(self) -> None:
        """A6: com o ganho no cache da versão do grafo, a preview e uma nova full não medem de novo e usam o mesmo valor."""

        with workspace_tempdir() as workdir:
            first = self.ready(workdir)
            self.assertEqual(len(gain_files(workdir)), 1)
            calls, counting = counting_measurements()
            with counting:
                preview = render_preview(workdir)
                second = render_full(workdir)

            self.assertEqual(calls, [])
            self.assertEqual(second["audio"]["loudness"], first["audio"]["loudness"])
            self.assertEqual(preview["audio"], {"present": True, "codec": "aac"})
            self.assertEqual(temporary_leftovers(workdir), [])

    def test_a7_changing_the_target_the_ceiling_or_the_mix_gives_another_key_and_measures_again(self) -> None:
        """A7: alvo, teto ou mix alterados: a chave do ganho é outra, o valor é medido de novo e cada versão guarda o seu."""

        with workspace_tempdir() as workdir:
            self.ready(workdir)
            seen = {gain_files(workdir)[0].name}
            for change in ({"target_lufs": -16.0}, {"ceiling_dbfs": -3.0}, {"track_gain_db": -6}):
                with self.subTest(change=change):
                    retarget(workdir, **change)
                    calls, counting = counting_measurements()
                    with counting:
                        render_full(workdir)
                    names = {path.name for path in gain_files(workdir)}
                    self.assertGreaterEqual(len(calls), 1, "o ganho não foi medido de novo")
                    self.assertEqual(len(names - seen), 1, "a chave do ganho não mudou")
                    seen |= names

    def tamper(self, workdir: Path, payload: bytes, *, keep_manifest_consistent: bool) -> None:
        """Troca o conteúdo do único `.gain`; com `keep_manifest_consistent` o manifesto acompanha (só a validação pega)."""

        (path,) = gain_files(workdir)
        path.write_bytes(payload)
        if keep_manifest_consistent:
            manifest = path.parent / ".manifest.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data[path.name]["sha256"] = hashlib.sha256(payload).hexdigest()
            manifest.write_text(json.dumps(data), encoding="utf-8")

    def test_a8_a_tampered_gain_is_refused_nothing_reaches_the_filter_and_the_value_is_recomputed(self) -> None:
        """A8: ganho não numérico, infinito, NaN, booleano, fora da faixa ou com campo a mais: recusado e recalculado igual."""

        with workspace_tempdir() as workdir:
            first = self.ready(workdir)
            original = gain_files(workdir)[0].read_bytes()
            record = json.loads(original)
            variants = {
                "texto": {**record, "gain_db": "6.4"},
                "booleano": {**record, "gain_db": True},
                "acima": {**record, "gain_db": 30.5},
                "abaixo": {**record, "gain_db": -31},
                "campo a mais": {**record, "extra": 1},
                "medições zero": {**record, "measurements": 0},
            }
            payloads = {name: json.dumps(value).encode() for name, value in variants.items()}
            payloads["infinito"] = original.replace(b'"gain_db":' + json.dumps(record["gain_db"]).encode(), b'"gain_db":Infinity')
            payloads["nan"] = original.replace(b'"gain_db":' + json.dumps(record["gain_db"]).encode(), b'"gain_db":NaN')
            payloads["truncado"] = original[:20]
            for name, payload in payloads.items():
                for consistent in (True, False):
                    with self.subTest(valor=name, manifesto_acompanha=consistent):
                        self.assertIsNone(loudness.decode_gain(payload) if consistent else None)
                        self.tamper(workdir, payload, keep_manifest_consistent=consistent)
                        calls, counting = counting_measurements()
                        with counting:
                            again = render_full(workdir)
                        self.assertGreaterEqual(len(calls), 1, "o valor adulterado foi usado sem medir")
                        self.assertEqual(again["audio"]["loudness"], first["audio"]["loudness"])
                        self.assertEqual(json.loads(gain_files(workdir)[0].read_bytes()), record)

    def test_a9_a_gain_removed_by_ui_clean_is_recomputed_to_the_same_value(self) -> None:
        """A9: depois de `ui clean` (o núcleo `clean_review_cache`), a full mede de novo e chega ao mesmo ganho."""

        with workspace_tempdir() as workdir:
            first = self.ready(workdir)
            removed = ui_review.clean_review_cache(workdir)
            self.assertEqual(removed["preserved"], 0)
            self.assertEqual(gain_files(workdir), [])

            calls, counting = counting_measurements()
            with counting:
                again = render_full(workdir)

            self.assertGreaterEqual(len(calls), 1)
            self.assertEqual(again["audio"]["loudness"]["gain_db"], first["audio"]["loudness"]["gain_db"])
            self.assertEqual(len(gain_files(workdir)), 1)

    def test_a11_an_approval_recorded_before_the_phase_still_authorizes_the_full_with_the_same_hash(self) -> None:
        """A11: com o `approval.json` v2 de antes da phase, `render full` aceita sem `APPROVAL_STALE`; o hash e o arquivo não mudam.

        O plano não tem texto: com texto o registro v2 deixa de bastar e pede reaprovação (phase 21, `tests/test_approval.py`).
        """

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            remove_layers(workdir)
            recorded = write_legacy_approval(workdir)
            before = (workdir / "approval.json").read_bytes()

            payload = render_full(workdir)

            self.assertEqual(payload["plan_sha256"], recorded["plan_sha256"])
            self.assertEqual(payload["approval"]["plan_sha256"], recorded["plan_sha256"])
            self.assertEqual((workdir / "approval.json").read_bytes(), before)
            self.assertTrue(payload["audio"]["loudness"]["within_tolerance"])
            self.assertEqual(len(gain_files(workdir)), 1)

    def test_a26_under_disk_pressure_with_nothing_to_discard_the_full_is_published_with_the_measured_gain(self) -> None:
        """A26 (full): a gravação do ganho sem espaço não falha o comando; a full sai com o ganho medido e nada fica gravado."""

        with workspace_tempdir() as workdir:
            self.prepare(workdir, target=-14.0, limiter=True)
            approve_workflow(workdir)

            with patch.object(ui_review, "_record_owned", side_effect=OSError(errno.ENOSPC, "sem espaço")):
                payload = render_full(workdir)

            self.assertTrue((workdir / "full.mp4").is_file())
            self.assertTrue(payload["audio"]["loudness"]["within_tolerance"])
            self.assertEqual(gain_files(workdir), [])
            cache = workdir / ".tmp" / ".review-cache"
            self.assertEqual([item.name for item in cache.glob("*.part")] if cache.is_dir() else [], [])
            self.assertEqual(temporary_leftovers(workdir), [])
            # O valor medido valeu: o mesmo que uma full normal produz, medida de fora.
            measured = ebur128_metrics(workdir / "full.mp4")
            self.assertAlmostEqual(measured["integrated_lufs"], -14.0, delta=loudness.TOLERANCE_LU)


if __name__ == "__main__":
    unittest.main()
