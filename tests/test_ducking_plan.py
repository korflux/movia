"""Testes do contrato do plano `audio_processing.ducking` (phase 19, passo 2: A1, A2 e o envelope sem ducking).

Rota real de validação (`validate_plan` e `plan validate`) sobre as fontes do fixture `workflow`, que o FFprobe lê de
verdade; nada do projeto é simulado. A2 é parametrizado pela tabela da spec, com cada borda aceita e o primeiro valor
recusado. A recusa também é provada pela CLI: envelope `PLAN_INVALID` sem ecoar o valor enviado e sem gravar arquivo.
O hash e a aprovação do ducking ficam em `tests/test_approval.py` (A12).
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
from editor.plan.schema import DUCKING_DEFAULTS
from editor.plan.validation import validate_plan
from tests.support import remove_tree, require_fixtures, require_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
SENTINEL = "valor-sentinela-4471"
"""Texto enviado como valor inválido para provar que a mensagem de recusa não o ecoa."""


def plan_with(audio_processing: object) -> dict[str, object]:
    """Plano do fixture `workflow` com o `audio_processing` dado (valor cru, inclusive inválido); `None` remove o campo."""

    document = json.loads((WORKFLOW_DIR / "plan.json").read_text(encoding="utf-8"))
    if audio_processing is None:
        document.pop("audio_processing", None)
    else:
        document["audio_processing"] = audio_processing
    return document


@contextmanager
def workdir_with(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário `tmp-ducking-plan-<uuid>` com as fontes do fixture e o plano dado; removido ao sair."""

    path = PROJECT_ROOT / f"tmp-ducking-plan-{uuid4().hex}"
    path.mkdir()
    try:
        shutil.copytree(WORKFLOW_DIR / "sources", path / "sources")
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


ACCEPTED = {
    "reduction_db -40": {"reduction_db": -40},
    "reduction_db 0": {"reduction_db": 0},
    "attack_s 0,01": {"attack_s": 0.01},
    "attack_s 2": {"attack_s": 2},
    "release_s 0,05": {"release_s": 0.05},
    "release_s 5": {"release_s": 5},
}
REJECTED = {
    "reduction_db -41": {"reduction_db": -41},
    "reduction_db 0,5": {"reduction_db": 0.5},
    "attack_s 0,009": {"attack_s": 0.009},
    "attack_s 2,01": {"attack_s": 2.01},
    "release_s 0,049": {"release_s": 0.049},
    "release_s 5,01": {"release_s": 5.01},
    "campo desconhecido": {"threshold_db": -30},
    "reduction_db como texto": {"reduction_db": "-12"},
    "reduction_db booleano": {"reduction_db": True},
    "reduction_db nulo": {"reduction_db": None},
    "texto com sentinela": {"attack_s": SENTINEL},
}
WRONG_TYPES = {"true": True, "texto": "sim", "número": 1, "zero": 0, "nulo": None, "lista": []}


class DuckingPlanTests(unittest.TestCase):
    """A1 e A2: aceitação com padrões, recusa por faixa, campo e tipo, e envelope intacto sem ducking."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        require_fixtures(WORKFLOW_DIR / "plan.json", WORKFLOW_DIR / "sources")

    def test_a1_objeto_vazio_e_aceito_com_os_padroes_no_envelope(self) -> None:
        """A1: `ducking: {}` valida e a CLI devolve os padrões -12, 0,1 e 0,6 em `data.audio_processing.ducking`."""

        with workdir_with(plan_with({"ducking": {}})) as workdir:
            result = run_cli("plan", "validate", "--workdir", str(workdir), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        ducking = json.loads(result.stdout)["data"]["audio_processing"]["ducking"]
        self.assertEqual(ducking, {"reduction_db": -12.0, "attack_s": 0.1, "release_s": 0.6})
        self.assertEqual(ducking, DUCKING_DEFAULTS)

    def test_a1_campos_declarados_valem_e_os_ausentes_recebem_o_padrao(self) -> None:
        """A1: um campo declarado vale o declarado e os outros dois valem o padrão."""

        with workdir_with(plan_with({"ducking": {"reduction_db": -20}})) as workdir:
            ducking = validate_plan(workdir)["audio_processing"]["ducking"]
        self.assertEqual(ducking, {"reduction_db": -20.0, "attack_s": 0.1, "release_s": 0.6})

    def test_a2_cada_borda_aceita_valida(self) -> None:
        """A2: cada limite aceito da tabela valida com sucesso."""

        for name, fields in ACCEPTED.items():
            with self.subTest(caso=name), workdir_with(plan_with({"ducking": fields})) as workdir:
                ducking = validate_plan(workdir)["audio_processing"]["ducking"]
                for key, value in fields.items():
                    self.assertEqual(ducking[key], float(value))

    def test_a2_cada_caso_recusado_da_tabela(self) -> None:
        """A2: cada caso recusado dá `PLAN_INVALID` pela CLI, sem ecoar o valor e sem gravar arquivo."""

        for name, fields in REJECTED.items():
            with self.subTest(caso=name), workdir_with(plan_with({"ducking": fields})) as workdir:
                before = sorted(path.name for path in workdir.iterdir())
                result = run_cli("plan", "validate", "--workdir", str(workdir), "--json")
                after = sorted(path.name for path in workdir.iterdir())
                envelope = json.loads(result.stdout)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(envelope["error"]["code"], "PLAN_INVALID")
                self.assertNotIn(SENTINEL, result.stdout + result.stderr)
                self.assertEqual(before, after)

    def test_a2_tipo_errado_de_ducking_e_recusado(self) -> None:
        """A2: `ducking` `true`, texto, número, `null` e lista dão `PLAN_INVALID` sem ecoar o valor."""

        for name, value in WRONG_TYPES.items():
            with self.subTest(caso=name), workdir_with(plan_with({"ducking": value})) as workdir:
                with self.assertRaises(CliError) as raised:
                    validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn("sim", raised.exception.message)

    def test_sem_ducking_ou_com_false_o_envelope_e_o_da_2_11_0(self) -> None:
        """Plano sem o campo e plano com `false` devolvem `audio_processing.ducking` igual a `false`, como na 2.11.0."""

        for name, processing in (("sem audio_processing", None), ("sem ducking", {}), ("false", {"ducking": False})):
            with self.subTest(caso=name), workdir_with(plan_with(processing)) as workdir:
                self.assertIs(validate_plan(workdir)["audio_processing"]["ducking"], False)


if __name__ == "__main__":
    unittest.main()
