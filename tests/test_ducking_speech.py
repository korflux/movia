"""Testes da fala do ducking (phase 19, passo 3: A3 e A4) e do mapa fonte -> timeline compartilhado com as legendas.

Rota real: `render preview` e `render full` pela CLI sobre as fontes do fixture `workflow` (FFprobe real), com a análise de
áudio gravada pelo teste no formato que `analyze audio` publica (`analysis/audio/<id>.json`). O mapa da fala para a
timeline é provado em `attach_ducking_speech` com análises de silêncio escritas à mão, para o resultado esperado ser
calculável. `plan validate` e `approve` não leem a análise e ficam provados aqui também.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from uuid import uuid4

from editor.analysis.speech import MAX_AUDIO_ANALYSIS_BYTES, same_source
from editor.analysis.audio import MAX_AUDIO_WINDOWS
from editor.contracts import CliError
from editor.plan.validation import attach_ducking_speech, load_validated_plan, validate_plan
from tests.support import remove_tree, require_fixtures, require_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
DURATION_S = 2.0
"""Duração de cada fonte do fixture `workflow` (main, broll-01 e music-01)."""


def plan_document(*, ducking: object = {}, voice_track: dict[str, object] | None = None) -> dict[str, object]:
    """Plano de 2 s: `main` 0-1 em `keep`, `broll-01` 0-1 com a fala de `main` 1-2 em `replace` e música de 0 a 2.

    `voice_track` acrescenta uma trilha `role: voice` ao plano; a música (`music-01`) não é fonte de voz.
    """

    document: dict[str, object] = {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "broll-01", "kind": "video", "path": "sources/broll.mp4"},
            {"id": "music-01", "kind": "audio", "path": "sources/music.mp3"},
        ],
        "segments": [
            {
                "video": {"source_id": "main", "in_s": 0, "out_s": 1, "fit": "preserve"},
                "audio": {"mode": "keep", "tracks": [{"source_id": "main", "in_s": 0, "out_s": 1, "gain_db": 0}]},
            },
            {
                "video": {"source_id": "broll-01", "in_s": 0, "out_s": 1, "fit": "preserve"},
                "audio": {"mode": "replace", "tracks": [{"source_id": "main", "in_s": 1, "out_s": 2, "gain_db": 0}]},
            },
        ],
        "cuts": [],
        "layers": [],
        "audio_tracks": [{"source_id": "music-01", "role": "music", "start_s": 0, "end_s": 2, "gain_db": -6}],
        "audio_processing": {"ducking": ducking},
    }
    if voice_track is not None:
        document["audio_tracks"].append(voice_track)  # type: ignore[union-attr]
    return document


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário `tmp-ducking-speech-<uuid>` com as fontes do fixture e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-ducking-speech-{uuid4().hex}"
    path.mkdir()
    try:
        shutil.copytree(WORKFLOW_DIR / "sources", path / "sources")
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


def source_size(workdir: Path, source_id: str) -> int:
    """Tamanho em bytes da fonte atual, como a validação o registra."""

    return next(int(record["size_bytes"]) for record in validate_plan(workdir)["sources"] if record["id"] == source_id)


def write_analysis(
    workdir: Path,
    source_id: str,
    silence: list[tuple[float, float]],
    *,
    size_bytes: int | None = None,
    duration_seconds: float = DURATION_S,
) -> Path:
    """Grava `analysis/audio/<id>.json` no formato do `analyze audio`, com os silêncios dados.

    Sem `size_bytes` usa o tamanho real da fonte; passe outro valor para simular análise de outro arquivo.
    """

    directory = workdir / "analysis" / "audio"
    directory.mkdir(parents=True, exist_ok=True)
    artifact = {
        "schema_version": 1,
        "source": {
            "id": source_id,
            "size_bytes": source_size(workdir, source_id) if size_bytes is None else size_bytes,
            "duration_seconds": duration_seconds,
        },
        "audio": {
            "silence_threshold_dbfs": -45.0,
            "silence_min_duration_seconds": 0.3,
            "silence": [{"start_s": start, "end_s": end, "duration_s": round(end - start, 6)} for start, end in silence],
        },
    }
    path = directory / f"{source_id}.json"
    path.write_text(json.dumps(artifact), encoding="utf-8")
    return path


def run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Executa o ponto de entrada real da CLI."""

    return subprocess.run(
        [sys.executable, "-B", "-m", "editor", *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def speech_of(workdir: Path) -> list[tuple[float, float]]:
    """Fala em tempo de timeline que `attach_ducking_speech` entrega ao grafo."""

    document, validation = load_validated_plan(workdir)
    return attach_ducking_speech(workdir, document, validation)["_ducking_speech"]


class DuckingSpeechCliTests(unittest.TestCase):
    """A3 e A4 pela CLI: a análise ausente ou desatualizada recusa preview e full sem gravar."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_DIR / "plan.json", WORKFLOW_DIR / "sources")

    def assert_refused(self, workdir: Path, code: str) -> None:
        """Preview e full (depois de aprovar) recusam com `code` e não deixam `preview.mp4` nem `full.mp4`."""

        base = ("--workdir", str(workdir), "--json")
        approved = run_cli("approve", *base)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        for command in ("preview", "full"):
            with self.subTest(command=command):
                result = run_cli("render", command, *base)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout)["error"]["code"], code)
                self.assertFalse((workdir / f"{command}.mp4").exists())

    def test_a3_fonte_de_voz_sem_analise_e_analysis_required(self) -> None:
        """A3: com ducking e a fonte de voz sem análise, preview e full dão `ANALYSIS_REQUIRED`; validate e approve passam."""

        with workdir_with(plan_document()) as workdir:
            validated = run_cli("plan", "validate", "--workdir", str(workdir), "--json")
            self.assertEqual(validated.returncode, 0, validated.stderr)
            self.assert_refused(workdir, "ANALYSIS_REQUIRED")

    def test_a3_so_uma_das_fontes_de_voz_sem_analise_tambem_recusa(self) -> None:
        """A3: com `main` analisada e a trilha `voice` de `broll-01` sem análise, a recusa é `ANALYSIS_REQUIRED`."""

        voice = {"source_id": "broll-01", "role": "voice", "start_s": 0, "end_s": 0.4, "in_s": 0.8}
        with workdir_with(plan_document(voice_track=voice)) as workdir:
            write_analysis(workdir, "main", [(0.0, 0.3)])
            self.assert_refused(workdir, "ANALYSIS_REQUIRED")

    def test_a4_analise_de_outro_tamanho_e_analysis_stale(self) -> None:
        """A4: análise registrada com outro tamanho de fonte dá `ANALYSIS_STALE` em preview e full."""

        with workdir_with(plan_document()) as workdir:
            write_analysis(workdir, "main", [(0.0, 0.3)], size_bytes=source_size(workdir, "main") + 1)
            self.assert_refused(workdir, "ANALYSIS_STALE")

    def test_a4_analise_de_outra_duracao_e_analysis_stale(self) -> None:
        """A4: análise registrada com outra duração da fonte dá `ANALYSIS_STALE` em preview e full."""

        with workdir_with(plan_document()) as workdir:
            write_analysis(workdir, "main", [(0.0, 0.3)], duration_seconds=DURATION_S + 0.5)
            self.assert_refused(workdir, "ANALYSIS_STALE")

    def test_a12_aprovacao_vencida_vence_a_checagem_de_analise_na_full(self) -> None:
        """A barreira de aprovação vem antes da análise: plano alterado sem análise na full dá `APPROVAL_STALE`."""

        with workdir_with(plan_document()) as workdir:
            base = ("--workdir", str(workdir), "--json")
            self.assertEqual(run_cli("approve", *base).returncode, 0)
            document = plan_document(ducking={"reduction_db": -20})
            (workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            result = run_cli("render", "full", *base)
            self.assertEqual(json.loads(result.stdout)["error"]["code"], "APPROVAL_STALE")


class DuckingSpeechMapTests(unittest.TestCase):
    """O mapa da fala: complemento do silêncio, janelas dos segmentos, trilhas `voice`, loop e união."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_DIR / "plan.json", WORKFLOW_DIR / "sources")

    def test_sem_ducking_nao_le_a_analise_e_a_validacao_fica_intacta(self) -> None:
        """Com `ducking: false` ou sem o campo a validação não ganha `_ducking_speech` e nenhuma análise é lida."""

        for name, ducking in (("false", False), ("sem o campo", None)):
            document = plan_document(ducking=ducking)
            if ducking is None:
                del document["audio_processing"]
            with self.subTest(caso=name), workdir_with(document) as workdir:
                loaded, validation = load_validated_plan(workdir)
                before = set(validation)
                attach_ducking_speech(workdir, loaded, validation)
                self.assertEqual(set(validation), before)
                self.assertNotIn("_ducking_speech", validation)

    def test_fala_dos_segmentos_une_trechos_vizinhos_e_a_musica_nao_exige_analise(self) -> None:
        """A fala de `main` nos dois segmentos vira tempos da timeline e se une no encontro; `music-01` não é lida."""

        with workdir_with(plan_document()) as workdir:
            # Fala de main: (0,3 a 1,2) e (1,5 a 2,0). Segmento 1 lê main 0-1 em 0-1; segmento 2 lê main 1-2 em 1-2.
            write_analysis(workdir, "main", [(0.0, 0.3), (1.2, 1.5)])
            self.assertEqual(speech_of(workdir), [(0.3, 1.2), (1.5, 2.0)])

    def test_trilha_voice_soma_a_fala_dos_segmentos(self) -> None:
        """A trilha `role: voice` de `broll-01` (lê 0,8 a 1,2 em 0 a 0,4) entra na união com a fala dos segmentos."""

        voice = {"source_id": "broll-01", "role": "voice", "start_s": 0, "end_s": 0.4, "in_s": 0.8}
        with workdir_with(plan_document(voice_track=voice)) as workdir:
            write_analysis(workdir, "main", [(0.0, 0.3), (1.2, 1.5)])
            write_analysis(workdir, "broll-01", [(0.0, 1.0)])
            # A fala de broll-01 é (1,0 a 2,0); lendo 0,8 a 1,2 em 0 a 0,4, vira (0,2 a 0,4) na timeline.
            self.assertEqual(speech_of(workdir), [(0.2, 1.2), (1.5, 2.0)])

    def test_trilha_voice_em_loop_repete_o_recorte(self) -> None:
        """Trilha `voice` em `loop` (lê de 1,0 ao fim da fonte, período 1 s) repete a fala a cada período."""

        voice = {"source_id": "broll-01", "role": "voice", "start_s": 0, "end_s": 2, "in_s": 1.0, "loop": True}
        with workdir_with(plan_document(voice_track=voice)) as workdir:
            write_analysis(workdir, "main", [(0.0, 2.0)])
            write_analysis(workdir, "broll-01", [(0.0, 1.2), (1.6, 2.0)])
            self.assertEqual(speech_of(workdir), [(0.2, 0.6), (1.2, 1.6)])

    def test_fonte_toda_em_silencio_nao_tem_fala_e_sem_silencio_toda_ela_e_fala(self) -> None:
        """Sem trechos de fala a lista é vazia; sem silêncio a fonte inteira, nos trechos lidos, é fala."""

        with workdir_with(plan_document()) as workdir:
            write_analysis(workdir, "main", [(0.0, DURATION_S)])
            self.assertEqual(speech_of(workdir), [])
            write_analysis(workdir, "main", [])
            self.assertEqual(speech_of(workdir), [(0.0, 2.0)])

    def test_analise_ilegivel_e_analysis_invalid_sem_eco(self) -> None:
        """JSON quebrado, chave duplicada e silêncio fora de ordem dão `ANALYSIS_INVALID` com mensagem fixa."""

        cases = {
            "json quebrado": "{",
            "chave duplicada": '{"schema_version":1,"schema_version":1}',
            "sem silêncio": json.dumps({"schema_version": 1, "source": {"size_bytes": "__SIZE__", "duration_seconds": 2.0}, "audio": {}}).replace(
                '"__SIZE__"', "__SIZE__"
            ),
            "schema errado": json.dumps({"schema_version": 2}),
        }
        for name, text in cases.items():
            with self.subTest(caso=name), workdir_with(plan_document()) as workdir:
                path = write_analysis(workdir, "main", [])
                path.write_text(text.replace("__SIZE__", str(source_size(workdir, "main"))), encoding="utf-8")
                with self.assertRaises(CliError) as raised:
                    speech_of(workdir)
                self.assertEqual(raised.exception.code, "ANALYSIS_INVALID")
                self.assertNotIn("tmp-ducking", raised.exception.message)

    def test_silencio_fora_de_ordem_e_analysis_invalid(self) -> None:
        """Silêncios sobrepostos ou além da duração registrada não formam artefato publicado."""

        for silence in ([(0.5, 1.0), (0.4, 0.8)], [(0.0, 3.0)]):
            with self.subTest(silence=silence), workdir_with(plan_document()) as workdir:
                write_analysis(workdir, "main", silence)
                with self.assertRaises(CliError) as raised:
                    speech_of(workdir)
                self.assertEqual(raised.exception.code, "ANALYSIS_INVALID")

    def test_arquivo_de_analise_nao_regular_e_analysis_invalid(self) -> None:
        """Pasta no lugar do arquivo `analysis/audio/main.json` é `ANALYSIS_INVALID`, nunca lida."""

        with workdir_with(plan_document()) as workdir:
            (workdir / "analysis" / "audio" / "main.json").mkdir(parents=True)
            with self.assertRaises(CliError) as raised:
                speech_of(workdir)
            self.assertEqual(raised.exception.code, "ANALYSIS_INVALID")


class SameSourceTests(unittest.TestCase):
    """O predicado único de "mesma fonte" e o teto de leitura da análise."""

    def test_same_source_compara_tamanho_e_duracao_em_seis_casas(self) -> None:
        """Igual no tamanho e na duração a 6 casas é a mesma fonte; outro tamanho, outra duração ou duração ausente, não."""

        self.assertTrue(same_source(10, 2.0000004, 10, 2.0))
        self.assertFalse(same_source(11, 2.0, 10, 2.0))
        self.assertFalse(same_source(10, 2.000002, 10, 2.0))
        self.assertFalse(same_source(10, None, 10, 2.0))

    def test_teto_de_leitura_comporta_a_analise_com_o_maximo_de_janelas(self) -> None:
        """O artefato com `MAX_AUDIO_WINDOWS` janelas no pior caso de tamanho de texto cabe em `MAX_AUDIO_ANALYSIS_BYTES`."""

        window = {"start_s": 3599.123456, "end_s": 3600.123456, "average_dbfs": -120.123, "peak_dbfs": -120.123}
        size = len(json.dumps([window] * MAX_AUDIO_WINDOWS, separators=(",", ":")))
        self.assertLess(size, MAX_AUDIO_ANALYSIS_BYTES)


if __name__ == "__main__":
    unittest.main()
