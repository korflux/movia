"""Testes da phase 16: `editor cuts suggest`, trechos a manter e candidatos a corte da fala (A1 a A11 da spec).

Prova pelo processo real da CLI (`python -m editor`), sobre transcrições sintéticas escritas aqui no
formato publicado por `analysis/transcription.py` (sem Whisper) e sobre fontes de 12 s geradas por
FFmpeg (vídeo a 30000/1001 com AAC, e só áudio), porque a grade de quadros e a conferência da fonte
dependem de `inspect_source` real. Cobre, nesta ordem:

1. A1 a A4: o exemplo da spec (palavras `olá`... `tchau`) com a regra das pausas, o parâmetro
   `--min-pause-s`, a fonte só de áudio sem grade e os candidatos `pause`.
2. A4 (vício), A5 e A6: `né` como `filler`, `é` só com pausa, `repeat` e idioma fora de `pt`.
3. A7: argumento fora da faixa ou da janela é `ARGUMENT_INVALID` sem eco do valor, com bordas válidas aceitas.
4. A8: transcrição ausente (`ANALYSIS_REQUIRED`) ou fora do formato (`ANALYSIS_INVALID`), sem eco, e o trabalho intacto.
5. A9: fonte de outro tamanho, de outra duração ou removida é `ANALYSIS_STALE`, com o trabalho intacto a cada recusa.
6. A10: FFprobe ausente é `DEPENDENCY_MISSING` (exit 4); fonte de vídeo com taxa de quadros ilegível é `SOURCE_INVALID` (exit 3).
7. A11: o trabalho fica idêntico após o sucesso (também com janela), com `.tmp` vazio, e o teto de pausa da decisão 8 vale
   com a pausa arredondada em 6 casas e olha a próxima palavra mesmo fora da janela.
8. Smoke da ajuda: `cuts suggest --help` lista os parâmetros da regra.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import shutil
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from pathlib import Path
from typing import Any

from editor import cli, dependencies, media
from editor.analysis import cuts
from editor.analysis.transcript import Word
from tests.support import remove_tree, require_tools
from tests.test_captions_suggest import SECRET_MARKER, SOURCE_SHA256, artifact, inventory, publish, segment, word
from tests.test_cli_contract import run_module, workspace_tempdir


STATE_EXIT_CODE = 5
ARGUMENT_EXIT_CODE = 2
DEPENDENCY_EXIT_CODE = 4
MEDIA_EXIT_CODE = 3


# --- Fontes e transcrição do exemplo da spec ------------------------------------------------------------


def make_video(path: Path) -> None:
    """Fonte de vídeo de 12 s a 30000/1001 (H.264) com áudio AAC."""

    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30000/1001:d=12",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def make_audio(path: Path) -> None:
    """Fonte só de áudio de 12 s (WAV PCM), sem taxa de quadros."""

    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12", str(path),
        ],
        check=True,
    )


def example_words() -> list[dict[str, Any]]:
    """Palavras do exemplo da spec; as pausas entre elas são 0,8, 4 e 0,52 s."""

    return [
        word(" olá", 1.00, 1.40),
        word(" pessoal", 1.45, 1.90),
        word(" né", 2.70, 3.00),
        word(" vamos", 3.05, 3.40),
        word(" ver", 7.40, 7.70),
        word(" isso", 7.75, 8.10),
        word(" tchau", 8.62, 8.90),
    ]


def publish_for_source(
    workdir: Path,
    source: Path,
    words: list[dict[str, Any]],
    *,
    language: str = "pt",
    source_id: str = "main",
) -> dict[str, Any]:
    """Publica a transcrição sintética registrando caminho, tamanho e duração REAIS da fonte (como o publicador)."""

    metadata = media.inspect_source(source, require_audio=False)
    document = artifact(source_id, [segment(0, words)])
    document["transcription"]["language"] = language
    document["source"].update(
        path=str(source),
        size_bytes=metadata.size_bytes,
        duration_seconds=round(metadata.duration_seconds, 6),
        sha256=SOURCE_SHA256,
    )
    publish(workdir, source_id, document)
    return document


def init_workdir(parent: Path) -> Path:
    """Cria o trabalho pelo `init` real."""

    workdir = parent / "job"
    workdir.mkdir()
    initialized = run_module("init", "--workdir", str(workdir), "--json")
    assert initialized.returncode == 0, initialized.stderr
    return workdir


def suggest(workdir: Path | str, *arguments: str, source_id: str = "main") -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Roda `cuts suggest --json` no processo real e devolve o processo com o envelope já decodificado."""

    result = run_module("cuts", "suggest", "--workdir", str(workdir), "--source-id", source_id, *arguments, "--json")
    return result, json.loads(result.stdout)


def spans(payload: dict[str, Any], key: str = "keep") -> list[tuple[float, float]]:
    """Reduz `keep` a (in_s, out_s) para comparar com a tabela da spec."""

    return [(item["in_s"], item["out_s"]) for item in payload["data"][key]]


def by_type(payload: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """Candidatos de um tipo, na ordem da resposta."""

    return [item for item in payload["data"]["candidates"] if item["type"] == kind]


class CutsSuggestTests(unittest.TestCase):
    """A1 a A4 e A9: regra das pausas, grade, candidatos de pausa e conferência da fonte."""

    @classmethod
    def setUpClass(cls) -> None:
        """Gera as fontes uma vez (FFmpeg e FFprobe reais; ausência falha o teste, nunca pula)."""

        require_tools("ffmpeg", "ffprobe")
        cls.sources = workspace_tempdir_path()
        cls.video = cls.sources / "video.mp4"
        cls.audio = cls.sources / "audio.wav"
        make_video(cls.video)
        make_audio(cls.audio)

    @classmethod
    def tearDownClass(cls) -> None:
        """Remove as fontes geradas."""

        remove_tree(cls.sources)

    def test_a1_keep_follows_the_pause_rule_on_the_video_frame_grid(self) -> None:
        """A1: com o exemplo e os padrões, `keep` traz os quatro trechos da tabela, em ordem, e nada é escrito."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            before = inventory(workdir)
            result, payload = suggest(workdir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(payload["command"], "cuts suggest")
            self.assertEqual(payload["data"]["frame_rate"], "30000/1001")
            self.assertEqual(
                spans(payload),
                [(0.934267, 2.135467), (2.635967, 6.4064), (7.340667, 8.341667), (8.541867, 9.142467)],
            )
            self.assertEqual({item["source_id"] for item in payload["data"]["keep"]}, {"main"})
            self.assertEqual(inventory(workdir), before)

    def test_a2_min_pause_parameter_changes_the_grouping(self) -> None:
        """A2: com `--min-pause-s 1`, as pausas de 0,8 e 0,52 s não separam mais os trechos."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            _, payload = suggest(workdir, "--min-pause-s", "1")
            self.assertEqual(spans(payload), [(0.934267, 6.4064), (7.340667, 9.142467)])

    def test_a3_audio_only_source_has_no_grid_and_short_keep_is_a_candidate(self) -> None:
        """A3: fonte só de áudio sai sem taxa, com tempos brutos, e `tchau` (0,56 s) vira `short_keep`."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.audio, example_words())
            result, payload = suggest(workdir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(payload["data"]["frame_rate"])
            self.assertEqual(spans(payload), [(0.95, 2.13), (2.65, 6.4), (7.35, 8.33)])
            short = by_type(payload, "short_keep")
            self.assertEqual([(item["in_s"], item["out_s"], item["words"]) for item in short], [(8.57, 9.13, ["tchau"])])

    def test_a4_pauses_are_candidates_with_edge_words_and_reason(self) -> None:
        """A4: as três pausas aparecem como `pause`, com `word_before`, `word_after` e `reason`."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            _, payload = suggest(workdir)
            pauses = by_type(payload, "pause")
            self.assertEqual(
                [(item["in_s"], item["out_s"], item["word_before"], item["word_after"]) for item in pauses],
                [
                    (1.9, 2.7, "pessoal", "né"),
                    (3.4, 7.4, "vamos", "ver"),
                    (8.1, 8.62, "isso", "tchau"),
                ],
            )
            for item in pauses:
                self.assertTrue(item["reason"])

    def test_a4_filler_from_the_closed_list_is_a_candidate_and_never_a_cut(self) -> None:
        """A4: `né` (2,70-3,00) é `filler` com as palavras vizinhas e continua dentro de `keep`."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            _, payload = suggest(workdir)
            self.assertTrue(payload["data"]["fillers_checked"])
            fillers = by_type(payload, "filler")
            self.assertEqual(
                [(item["in_s"], item["out_s"], item["word_before"], item["word_after"]) for item in fillers],
                [(2.7, 3.0, "pessoal", "vamos")],
            )
            self.assertTrue(fillers[0]["reason"])
            # Nenhuma fala é cortada: o trecho de `né vamos` segue inteiro em `keep`.
            self.assertIn((2.635967, 6.4064), spans(payload))

    def test_a5_ambiguous_e_needs_a_pause_and_repeat_spans_first_to_last_start(self) -> None:
        """A5: `é` só é vício com pausa ao lado; `eu Eu,` é `repeat` e os trechos a manter não dependem disso."""

        words = [
            word(" isso", 0.00, 0.40),
            word(" é", 0.45, 0.60),  # sem pausa dos dois lados: nenhum candidato
            word(" bom", 0.65, 0.90),
            word(" é", 1.60, 1.80),  # pausa de 0,7 s antes: vício
            word(" eu", 1.85, 2.00),
            word(" Eu,", 2.05, 2.20),  # repete `eu`; a última fica
        ]
        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, words)
            _, payload = suggest(workdir)
            self.assertEqual(
                [(item["in_s"], item["out_s"], item["word_before"], item["word_after"]) for item in by_type(payload, "filler")],
                [(1.6, 1.8, "bom", "eu")],
            )
            self.assertEqual(
                [(item["in_s"], item["out_s"], item["word_before"], item["word_after"]) for item in by_type(payload, "repeat")],
                [(1.85, 2.05, "é", "Eu,")],
            )
            # Só pausas decidem `keep`: a transcrição sem vício nem repetição produz os mesmos trechos.
            plain = [word(" isso", 0.00, 0.40), word(" um", 0.45, 0.60), word(" bom", 0.65, 0.90),
                     word(" dois", 1.60, 1.80), word(" eu", 1.85, 2.00), word(" tres", 2.05, 2.20)]
            publish_for_source(workdir, self.video, plain)
            _, reference = suggest(workdir)
            self.assertEqual(spans(payload), spans(reference))
            self.assertEqual(by_type(reference, "filler") + by_type(reference, "repeat"), [])

    def test_a6_outside_portuguese_no_filler_is_suggested_but_pauses_and_repeats_remain(self) -> None:
        """A6: em `en`, `tipo` não é vício, `fillers_checked` é falso e pausas e repetições seguem."""

        words = [
            word(" eu", 1.85, 2.00),
            word(" Eu,", 2.05, 2.20),
            word(" tipo", 3.00, 3.30),
        ]
        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, words, language="en")
            _, payload = suggest(workdir)
            self.assertFalse(payload["data"]["fillers_checked"])
            self.assertEqual(by_type(payload, "filler"), [])
            self.assertEqual(len(by_type(payload, "repeat")), 1)
            self.assertEqual(len(by_type(payload, "pause")), 1)
            publish_for_source(workdir, self.video, words, language="pt")
            _, portuguese = suggest(workdir)
            self.assertTrue(portuguese["data"]["fillers_checked"])
            self.assertEqual(len(by_type(portuguese, "filler")), 1)
            self.assertEqual(spans(portuguese), spans(payload))

    def assert_error(self, result: subprocess.CompletedProcess[str], payload: dict[str, Any], code: str, exit_code: int) -> None:
        """Envelope de erro seguro: código estável, exit code da família, stderr vazio, sem dados e sem traceback."""

        self.assertEqual(result.returncode, exit_code, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], code)
        self.assertEqual(payload["error"]["exit_code"], exit_code)
        self.assertNotIn("data", payload)
        self.assertNotIn("Traceback", result.stdout)

    def test_a7_invalid_arguments_are_refused_without_echoing_the_value(self) -> None:
        """A7: fora da faixa, não numérico ou janela invertida é `ARGUMENT_INVALID` (exit 2), sem eco, antes de ler o trabalho."""

        cases = {
            "--min-pause-s": ["0.09", "10.01", "abc", "-1", "1e3", "77770"],
            "--pad-before-s": ["1.01", "zz"],
            "--pad-after-s": ["1.01", "zz"],
            "--max-pause-keep-s": ["0.99", "30.01", "zz"],
            "--min-keep-s": ["5.01", "zz"],
        }
        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            before = inventory(workdir)
            for flag, values in cases.items():
                for value in values:
                    with self.subTest(flag=flag, value=value):
                        result, payload = suggest(workdir, flag, value)
                        self.assert_error(result, payload, "ARGUMENT_INVALID", ARGUMENT_EXIT_CODE)
                        self.assertNotIn(value, payload["error"]["message"])
                        self.assertIn(flag, payload["error"]["message"])
            for window in (("--start-s", "5", "--end-s", "5"), ("--start-s", "5", "--end-s", "4"), ("--start-s", "x")):
                with self.subTest(window=window):
                    result, payload = suggest(workdir, *window)
                    self.assert_error(result, payload, "ARGUMENT_INVALID", ARGUMENT_EXIT_CODE)
            # Argumento inválido vence um trabalho inexistente: nada é lido antes da validação.
            result, payload = suggest(parent / "nao-existe", "--min-pause-s", "x")
            self.assert_error(result, payload, "ARGUMENT_INVALID", ARGUMENT_EXIT_CODE)
            # Bordas válidas: os limites das faixas são aceitos.
            borders = (
                ("--min-pause-s", "0.1"), ("--min-pause-s", "10"), ("--pad-after-s", "0"), ("--pad-before-s", "1"),
                ("--max-pause-keep-s", "1"), ("--max-pause-keep-s", "30"), ("--min-keep-s", "0"), ("--min-keep-s", "5"),
            )
            for flag, value in borders:
                with self.subTest(borda=(flag, value)):
                    result, _ = suggest(workdir, flag, value)
                    self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(inventory(workdir), before)

    def test_a8_missing_or_malformed_transcription_is_a_state_error_without_echo(self) -> None:
        """A8: sem transcrição é `ANALYSIS_REQUIRED`; fora do formato é `ANALYSIS_INVALID`, ambos exit 5 e sem eco."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            empty = inventory(workdir)
            result, payload = suggest(workdir, source_id="ausente")
            self.assert_error(result, payload, "ANALYSIS_REQUIRED", STATE_EXIT_CODE)
            self.assertEqual(inventory(workdir), empty)
            document = publish_for_source(workdir, self.video, example_words())
            publish(workdir, "quebrada", "{" + SECRET_MARKER)
            sem_caminho = json.loads(json.dumps(document))
            sem_caminho["source"]["id"] = "semcaminho"
            del sem_caminho["source"]["path"]
            publish(workdir, "semcaminho", sem_caminho)
            before = inventory(workdir)
            for source_id in ("quebrada", "semcaminho"):
                with self.subTest(source_id=source_id):
                    result, payload = suggest(workdir, source_id=source_id)
                    self.assert_error(result, payload, "ANALYSIS_INVALID", STATE_EXIT_CODE)
                    self.assertNotIn(SECRET_MARKER, result.stdout)
            self.assertEqual(inventory(workdir), before)

    def test_a10_missing_ffprobe_is_a_dependency_error_with_exit_4(self) -> None:
        """A10: sem FFprobe local, `DEPENDENCY_MISSING` (exit 4) pelo despacho real da CLI, sem escrever nada."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            before = inventory(workdir)
            real = dependencies.resolve_executable
            captured = io.StringIO()
            argv = ["cuts", "suggest", "--workdir", str(workdir), "--source-id", "main", "--json"]
            with patch("editor.dependencies.resolve_executable", lambda name: None if name == "ffprobe" else real(name)):
                with redirect_stdout(captured):
                    exit_code = cli.main(argv)
            payload = json.loads(captured.getvalue())
            self.assertEqual(exit_code, DEPENDENCY_EXIT_CODE)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "DEPENDENCY_MISSING")
            self.assertEqual(payload["error"]["exit_code"], DEPENDENCY_EXIT_CODE)
            self.assertEqual(inventory(workdir), before)

    def test_unreadable_video_frame_rate_is_source_invalid_with_exit_3(self) -> None:
        """Fonte com vídeo e taxa de quadros ilegível é `SOURCE_INVALID` (exit 3), sem grade calada e sem escrever."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            before = inventory(workdir)
            real = media.inspect_source(self.video, require_audio=False)
            unreadable = dataclasses.replace(real, video_frame_rate_ratio=None)
            captured = io.StringIO()
            argv = ["cuts", "suggest", "--workdir", str(workdir), "--source-id", "main", "--json"]
            with patch("editor.media.inspect_source", lambda *args, **kwargs: unreadable):
                with redirect_stdout(captured):
                    exit_code = cli.main(argv)
            payload = json.loads(captured.getvalue())
            self.assertEqual(exit_code, MEDIA_EXIT_CODE)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "SOURCE_INVALID")
            self.assertEqual(payload["error"]["exit_code"], MEDIA_EXIT_CODE)
            self.assertEqual(inventory(workdir), before)

    def test_window_end_before_a_distant_word_still_applies_the_pause_ceiling(self) -> None:
        """Decisão 8: com `--end-s` antes de `c`, a pausa real até `c` (4,1 s) passa do teto e o trecho termina 3 s depois de `b`."""

        words = [word(" a", 1.00, 1.40), word(" b", 1.50, 1.90), word(" c", 6.00, 6.30)]
        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.audio, words)
            result, payload = suggest(workdir, "--end-s", "3")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(spans(payload), [(0.95, 4.9)])

    def test_a11_workdir_is_identical_after_success_with_an_empty_tmp(self) -> None:
        """A11: em sucesso a lista de arquivos, tamanhos e datas é a mesma antes e depois, com `.tmp` vazio."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            publish_for_source(workdir, self.video, example_words())
            before = inventory(workdir)
            result, _ = suggest(workdir, "--start-s", "1", "--end-s", "9", "--min-keep-s", "0")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(inventory(workdir), before)
            self.assertEqual(list((workdir / ".tmp").iterdir()), [])

    def test_a9_changed_or_removed_source_is_stale_with_no_candidates(self) -> None:
        """A9: tamanho diferente, duração diferente ou fonte removida recusam com `ANALYSIS_STALE` (exit 5)."""

        with workspace_tempdir() as parent:
            workdir = init_workdir(parent)
            copy = parent / "copia.wav"
            shutil.copyfile(self.audio, copy)
            document = publish_for_source(workdir, copy, example_words())
            before = inventory(workdir)

            def stale(label: str) -> None:
                with self.subTest(caso=label):
                    published = inventory(workdir)
                    result, payload = suggest(workdir)
                    self.assertEqual(result.returncode, STATE_EXIT_CODE, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["error"]["code"], "ANALYSIS_STALE")
                    self.assertNotIn("data", payload)
                    self.assertNotIn(str(copy), result.stdout)
                    self.assertEqual(inventory(workdir), published)

            document["source"]["size_bytes"] += 1
            publish(workdir, "main", document)
            stale("tamanho")
            document["source"]["size_bytes"] -= 1
            document["source"]["duration_seconds"] += 0.000001
            publish(workdir, "main", document)
            stale("duração")
            document["source"]["duration_seconds"] -= 0.000001
            publish(workdir, "main", document)
            result, _ = suggest(workdir)
            self.assertEqual(result.returncode, 0, result.stderr)
            os.remove(copy)
            stale("removida")
            self.assertEqual(inventory(workdir).keys(), before.keys())

    def test_help_lists_the_cuts_group(self) -> None:
        """Smoke: `cuts suggest --help` lista os parâmetros da regra e sai com 0."""

        result = run_module("cuts", "suggest", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--source-id", "--start-s", "--min-pause-s", "--pad-before-s", "--pad-after-s", "--max-pause-keep-s", "--min-keep-s"):
            self.assertIn(flag, result.stdout)


class GroupIntervalCeilingTests(unittest.TestCase):
    """R1 da review: o teto de pausa compara a pausa arredondada em 6 casas, sem depender do ponto flutuante."""

    PARAMS = cuts._Params(0.5, 0.05, 0.23, 3.0, 0.6)

    def interval(self, last_start: float, last_end: float, next_start: float) -> tuple[float, float]:
        """Fim do trecho de uma palavra seguida de outra que começa em `next_start`, sem grade."""

        last = Word(0, " a", last_start, last_end, None)
        following = Word(0, " b", next_start, next_start + 0.3, None)
        return cuts._group_interval([last], following, self.PARAMS, cuts._Grid(None), 12.0)

    def test_pause_of_exactly_three_seconds_never_triggers_the_ceiling(self) -> None:
        """6.4 - 3.4 vale 3.0000000000000004 em float, 4.5 - 1.5 vale 3.0: ambas terminam em `pad_after_s`."""

        self.assertEqual(self.interval(3.1, 3.4, 6.4)[1], 3.63)
        self.assertEqual(self.interval(1.2, 1.5, 4.5)[1], 1.73)

    def test_pause_above_three_seconds_triggers_the_ceiling(self) -> None:
        """3,000001 s passa do teto: o trecho termina `max_pause_keep_s` depois da última palavra."""

        self.assertEqual(self.interval(3.1, 3.4, 6.400001)[1], 6.4)


def workspace_tempdir_path() -> Path:
    """Pasta descartável `tmp-cuts-*` na raiz do projeto para as fontes (a limpeza é `remove_tree`)."""

    from uuid import uuid4

    from tests.test_cli_contract import PROJECT_ROOT

    path = PROJECT_ROOT / f"tmp-cuts-{uuid4().hex}"
    path.mkdir()
    return path


if __name__ == "__main__":
    unittest.main()
