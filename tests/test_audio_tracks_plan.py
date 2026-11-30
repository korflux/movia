"""Testes do contrato do plano `audio_tracks[]` (phase 17, passo 2: A1, A2 e A3).

Rota real de validação (`validate_plan` e `plan validate`) sobre as fontes do fixture `workflow`, que o FFprobe lê de
verdade; nada do projeto é simulado. A2 é parametrizado pela tabela da spec, com o limite aceito e o primeiro valor
recusado nos casos numéricos. A recusa também é provada pela CLI: envelope `PLAN_INVALID` sem ecoar o valor enviado.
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

from editor.contracts import CliError
from editor.plan.schema import AUDIO_TRACK_ROLES, MAX_AUDIO_TRACK_GAIN_POINTS, MAX_AUDIO_TRACKS
from editor.plan.validation import validate_plan
from tests.support import remove_tree, require_fixtures, require_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SOURCES = PROJECT_ROOT / "tests" / "fixtures" / "workflow" / "sources"
TIMELINE_SECONDS = 4.0
SENTINEL = "valor-sentinela-9137"
"""Texto que alguns casos de recusa enviam como valor inválido para provar que a mensagem não o ecoa."""


def base_plan() -> dict[str, object]:
    """Plano válido de 4 s (dois segmentos de 2 s) com uma fonte de áudio de 2 s (`music-01`) e duas de vídeo."""

    def segment(source_id: str) -> dict[str, object]:
        return {
            "video": {"source_id": source_id, "in_s": 0, "out_s": 2, "fit": "preserve"},
            "audio": {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": 0, "out_s": 2, "gain_db": 0}]},
        }

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "broll-01", "kind": "video", "path": "sources/broll.mp4"},
            {"id": "music-01", "kind": "audio", "path": "sources/music.mp3"},
        ],
        "segments": [segment("main"), segment("broll-01")],
        "cuts": [],
        "layers": [],
    }


def music_track(**changes: object) -> dict[str, object]:
    """Trilha de música válida de 0 a 2 s na timeline, lendo a fonte inteira de 2 s."""

    return {"source_id": "music-01", "role": "music", "start_s": 0, "end_s": 2, **changes}


def with_tracks(tracks: object, **root: object) -> dict[str, object]:
    """Plano base com `audio_tracks` e, se pedido, outros campos de topo."""

    document = base_plan()
    document["audio_tracks"] = tracks
    document.update(root)
    return document


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário `tmp-audio-tracks-plan-<uuid>` com as fontes do fixture e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-audio-tracks-plan-{uuid4().hex}"
    path.mkdir()
    try:
        shutil.copytree(WORKFLOW_SOURCES, path / "sources")
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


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


# Casos recusados da tabela do A2 (e variações de borda): nome e lista de trilhas.
REJECTED = {
    "campo desconhecido": [music_track(**{SENTINEL: 1})],
    "role fora da allowlist": [music_track(role=SENTINEL)],
    "role ausente": [{"source_id": "music-01", "start_s": 0, "end_s": 2}],
    "end_s além da timeline": [music_track(start_s=3, end_s=TIMELINE_SECONDS + 0.5)],
    "end_s igual a start_s": [music_track(start_s=1, end_s=1)],
    "end_s antes de start_s": [music_track(start_s=3, end_s=1)],
    "start_s negativo": [music_track(start_s=-0.5)],
    "fonte desconhecida": [music_track(source_id=SENTINEL)],
    "fonte curta sem loop": [music_track(start_s=0, end_s=3)],
    "in_s deixa a fonte curta": [music_track(in_s=1, end_s=2.5)],
    "fades acima da duração": [music_track(end_s=2, fade_in_s=1.5, fade_out_s=1)],
    "fade negativo": [music_track(fade_in_s=-0.1)],
    "pontos fora de ordem": [music_track(gain_points=[{"t_s": 1, "gain_db": 0}, {"t_s": 0.5, "gain_db": 0}])],
    "pontos com t_s repetido": [music_track(gain_points=[{"t_s": 1, "gain_db": 0}, {"t_s": 1, "gain_db": 0}])],
    "ponto fora da trilha": [music_track(gain_points=[{"t_s": 2.5, "gain_db": 0}])],
    "ponto com campo desconhecido": [music_track(gain_points=[{"t_s": 1, "gain_db": 0, SENTINEL: 1}])],
    "ganho -61": [music_track(gain_db=-61)],
    "ganho +13": [music_track(gain_db=13)],
    "ponto com ganho -61": [music_track(gain_points=[{"t_s": 1, "gain_db": -61}])],
    "ponto com ganho +13": [music_track(gain_points=[{"t_s": 1, "gain_db": 13}])],
    "65 pontos": [
        music_track(gain_points=[{"t_s": index / 100, "gain_db": 0} for index in range(MAX_AUDIO_TRACK_GAIN_POINTS + 1)])
    ],
    "33 itens": [music_track() for _ in range(MAX_AUDIO_TRACKS + 1)],
    "loop não booleano": [music_track(loop=SENTINEL)],
    "gain_db não numérico": [music_track(gain_db=SENTINEL)],
    "item que não é objeto": [SENTINEL],
}


class AudioTracksPlanTests(unittest.TestCase):
    """Valida `audio_tracks[]` pela rota real, com FFprobe e fontes reais."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg, FFprobe e as fontes do fixture."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_SOURCES)

    def test_a1_plano_com_trilhas_valida_e_devolve_timeline_e_trilhas_normalizadas(self) -> None:
        """A1: o plano com `audio_tracks` é aceito e o resultado traz a timeline e as trilhas com os padrões aplicados."""

        tracks = [
            music_track(in_s=0.5, end_s=1.5, gain_db=-3, fade_in_s=0.25, fade_out_s=0.25),
            {"source_id": "main", "role": "voice", "start_s": 1, "end_s": 3, "loop": True},
            music_track(
                role="effect",
                start_s=2,
                end_s=4,
                gain_points=[{"t_s": 0, "gain_db": 0}, {"t_s": 2, "gain_db": -12}],
            ),
        ]
        with workdir_with(with_tracks(tracks)) as workdir:
            result = validate_plan(workdir)

        self.assertEqual(result["timeline"]["duration_seconds"], TIMELINE_SECONDS)
        first, second, third = result["audio_tracks"]
        self.assertEqual([first["role"], second["role"], third["role"]], ["music", "voice", "effect"])
        self.assertEqual((first["start_s"], first["end_s"], first["in_s"], first["gain_db"]), (0.0, 1.5, 0.5, -3.0))
        self.assertEqual((first["fade_in_s"], first["fade_out_s"], first["loop"], first["gain_points"]), (0.25, 0.25, False, []))
        self.assertEqual((second["in_s"], second["gain_db"], second["loop"], second["fade_in_s"]), (0.0, 0.0, True, 0.0))
        self.assertEqual(third["gain_points"], [{"t_s": 0.0, "gain_db": 0.0}, {"t_s": 2.0, "gain_db": -12.0}])

    def test_a1_plano_sem_trilhas_nao_devolve_a_chave(self) -> None:
        """A1 (contrato aditivo): sem `audio_tracks` declarado o resultado não ganha a chave, nem com lista vazia."""

        with workdir_with(base_plan()) as workdir:
            self.assertNotIn("audio_tracks", validate_plan(workdir))
        with workdir_with(with_tracks([])) as workdir:
            self.assertNotIn("audio_tracks", validate_plan(workdir))

    def test_a2_limites_aceitos_32_trilhas_64_pontos_e_ganhos_de_borda(self) -> None:
        """A2 (borda aceita): 32 trilhas, 64 pontos, ganho -60 e +12 e `end_s` igual à timeline passam."""

        points = [{"t_s": index / 100, "gain_db": 12 if index % 2 else -60} for index in range(MAX_AUDIO_TRACK_GAIN_POINTS)]
        tracks = [music_track(gain_db=-60 if index % 2 else 12) for index in range(MAX_AUDIO_TRACKS - 1)]
        tracks.append(music_track(start_s=2, end_s=TIMELINE_SECONDS, gain_points=points))
        with workdir_with(with_tracks(tracks)) as workdir:
            result = validate_plan(workdir)
        self.assertEqual(len(result["audio_tracks"]), MAX_AUDIO_TRACKS)
        self.assertEqual(len(result["audio_tracks"][-1]["gain_points"]), MAX_AUDIO_TRACK_GAIN_POINTS)

    def test_a2_roles_da_allowlist_sao_aceitos(self) -> None:
        """A2: cada role da allowlist (`voice`, `music`, `effect`) é aceito."""

        self.assertEqual(set(AUDIO_TRACK_ROLES), {"voice", "music", "effect"})
        tracks = [music_track(role=role) for role in AUDIO_TRACK_ROLES]
        with workdir_with(with_tracks(tracks)) as workdir:
            self.assertEqual(len(validate_plan(workdir)["audio_tracks"]), 3)

    def test_a2_trilha_com_loop_cobre_alem_da_fonte(self) -> None:
        """A2: a fonte curta é aceita com `loop`, que a repete; a trilha pode durar mais que ela."""

        with workdir_with(with_tracks([music_track(end_s=TIMELINE_SECONDS, loop=True)])) as workdir:
            self.assertEqual(len(validate_plan(workdir)["audio_tracks"]), 1)

    def test_a2_casos_recusados_dao_plan_invalid_sem_ecoar_o_valor(self) -> None:
        """A2: cada caso da tabela é recusado com `PLAN_INVALID`, e o valor enviado não aparece na mensagem."""

        for name, tracks in REJECTED.items():
            with self.subTest(name):
                with workdir_with(with_tracks(tracks)) as workdir:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn(SENTINEL, raised.exception.message)

    def test_a2_fonte_de_imagem_sem_audio_e_recusada(self) -> None:
        """A2: fonte sem áudio compatível (imagem) dá `PLAN_INVALID`."""

        image = next((PROJECT_ROOT / "tests" / "fixtures" / "phase-1" / "images").iterdir())
        document = with_tracks([music_track(source_id="logo")])
        document["sources"] = [*document["sources"], {"id": "logo", "kind": "image", "path": f"sources/{image.name}"}]
        with workdir_with(document) as workdir:
            shutil.copy2(image, workdir / "sources" / image.name)
            with self.assertRaises(CliError) as raised:
                validate_plan(workdir)
        self.assertEqual(raised.exception.code, "PLAN_INVALID")

    def test_a2_valor_nao_e_ecoado_pela_cli_e_nada_e_gravado(self) -> None:
        """A2: pela CLI real, o campo desconhecido com nome sentinela dá `PLAN_INVALID` sem eco e sem gravar artefato."""

        with workdir_with(with_tracks([music_track(**{SENTINEL: 1})])) as workdir:
            before = sorted(path.name for path in workdir.iterdir())
            result = run_cli("plan", "validate", "--workdir", str(workdir), "--json")
            after = sorted(path.name for path in workdir.iterdir())
        envelope = json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(envelope["error"]["code"], "PLAN_INVALID")
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)
        self.assertEqual(before, after)

    def test_a2_audio_tracks_que_nao_e_lista_e_recusado(self) -> None:
        """A2: `audio_tracks` que não é lista dá `PLAN_INVALID`."""

        with workdir_with(with_tracks({"source_id": "music-01"})) as workdir:
            with self.assertRaises(CliError) as raised:
                validate_plan(workdir)
        self.assertEqual(raised.exception.code, "PLAN_INVALID")

    def test_a3_ducking_true_e_recusado_sem_ecoar_o_valor(self) -> None:
        """A3: `audio_processing.ducking` igual a `true` (o ducking é o objeto da phase 19) dá `PLAN_INVALID`, com ou sem trilhas."""

        for tracks in ([], [music_track()]):
            with self.subTest(tracks=len(tracks)):
                document = with_tracks(tracks, audio_processing={"ducking": True})
                with workdir_with(document) as workdir:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn("true", raised.exception.message.lower())


if __name__ == "__main__":
    unittest.main()
