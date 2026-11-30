"""Testes do campo `cuts[].crossfade` (phase 18, passo 2: A1 e A2).

Rota real de validação (`validate_plan` e `plan validate`) sobre as fontes do fixture `workflow`, que o FFprobe lê de
verdade; nada do projeto é simulado. A1 prova que a `timeline` traz o crossfade só nos cortes `true` e que o plano sem o
campo (ou com `false`) devolve a timeline da 2.9.0; A2 prova a recusa de não booleanos sem ecoar o valor e sem gravar.
O A9 (hash e `APPROVAL_STALE`) está em `tests/test_approval.py`.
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
from editor.plan.validation import validate_plan
from tests.support import remove_tree, require_fixtures, require_tools
from tests.test_audio_tracks_plan import base_plan

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SOURCES = PROJECT_ROOT / "tests" / "fixtures" / "workflow" / "sources"
SENTINEL = "valor-sentinela-4471"
"""Valor inválido de `crossfade` que a recusa não pode ecoar."""


def plan_with_cut(cut_type: str, **changes: object) -> dict[str, object]:
    """Plano base de dois segmentos de 1,5 s com um corte `cut_type` de 0,5 s depois do primeiro.

    As fontes têm 2 s: o vídeo usa 1,5 s e a faixa de áudio lê os 2 s inteiros, o que cobre a janela estendida de 2 s
    que o corte J (segmento seguinte) ou L (segmento anterior) cria.
    """

    document = base_plan()
    for segment in document["segments"]:
        segment["video"]["out_s"] = 1.5
    document["cuts"] = [{"after_segment": 1, "type": cut_type, "duration_s": 0.5, **changes}]
    return document


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário `tmp-crossfade-plan-<uuid>` com as fontes do fixture e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-crossfade-plan-{uuid4().hex}"
    path.mkdir()
    try:
        shutil.copytree(WORKFLOW_SOURCES, path / "sources")
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


class CrossfadePlanTests(unittest.TestCase):
    """Valida `cuts[].crossfade` pela rota real, com FFprobe e fontes reais."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFmpeg, FFprobe e as fontes do fixture."""

        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_SOURCES / "main.mp4", WORKFLOW_SOURCES / "broll.mp4", WORKFLOW_SOURCES / "music.mp3")

    def test_a1_corte_j_ou_l_com_crossfade_traz_o_campo_na_timeline(self) -> None:
        """A1: com corte J ou L com `crossfade: true`, a validação passa e a timeline traz a duração nos dois segmentos."""

        for cut_type in ("j", "l"):
            with self.subTest(cut_type):
                with workdir_with(plan_with_cut(cut_type, crossfade=True)) as workdir:
                    first, second = validate_plan(workdir)["timeline"]["segments"]
                self.assertEqual(first["crossfade_out_s"], 0.5)
                self.assertNotIn("crossfade_in_s", first)
                self.assertEqual(second["crossfade_in_s"], 0.5)
                self.assertNotIn("crossfade_out_s", second)

    def test_a1_sem_o_campo_ou_com_false_a_timeline_e_a_da_2_9_0(self) -> None:
        """A1: sem `crossfade`, ou com `false`, a timeline não ganha chave e a validação não muda de forma."""

        for cut_type in ("j", "l"):
            with self.subTest(cut_type):
                with workdir_with(plan_with_cut(cut_type)) as workdir:
                    absent = validate_plan(workdir)
                with workdir_with(plan_with_cut(cut_type, crossfade=False)) as workdir:
                    explicit_false = validate_plan(workdir)
                for segment in absent["timeline"]["segments"]:
                    self.assertFalse([key for key in segment if key.startswith("crossfade")])
                self.assertEqual(absent["timeline"], explicit_false["timeline"])
                self.assertEqual(absent["cut_count"], 1)

    def test_a2_crossfade_nao_booleano_da_plan_invalid_sem_ecoar_o_valor(self) -> None:
        """A2: `"sim"`, `1`, `null` e outros não booleanos dão `PLAN_INVALID`, e o valor não aparece na mensagem."""

        for value in ("sim", SENTINEL, 1, 0, None, [], {}, 1.5):
            with self.subTest(value=value):
                with workdir_with(plan_with_cut("j", crossfade=value)) as workdir:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn(SENTINEL, raised.exception.message)

    def test_a2_pela_cli_a_recusa_nao_ecoa_o_valor_e_nao_grava_arquivo(self) -> None:
        """A2: pela CLI real, o envelope é `PLAN_INVALID`, sem o valor enviado e sem arquivo novo no trabalho."""

        with workdir_with(plan_with_cut("l", crossfade=SENTINEL)) as workdir:
            before = sorted(path.name for path in workdir.iterdir())
            result = subprocess.run(
                [sys.executable, "-B", "-m", "editor", "plan", "validate", "--workdir", str(workdir), "--json"],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            after = sorted(path.name for path in workdir.iterdir())
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["error"]["code"], "PLAN_INVALID")
        self.assertNotIn(SENTINEL, result.stdout + result.stderr)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
