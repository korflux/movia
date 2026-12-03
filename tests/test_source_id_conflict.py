"""Testes do `SOURCE_ID_CONFLICT`, do aviso `unreadable_plans` e das recusas de `plans/` nos cinco comandos por plano.

O `source_id` é do trabalho (os derivados compartilhados são por id): o mesmo id com arquivo diferente entre a
raiz e `plans/<nome>/` recusa o comando com `SOURCE_ID_CONFLICT` (exit 5) sem gravar nada. Um `plan.json`
ilegível em outra pasta só avisa, em `data.unreadable_plans`, campo que fica ausente quando não há aviso. As
provas usam a CLI real num trabalho `tmp-source-id-conflict-<uuid>` copiado de `tests/fixtures/workflow`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from uuid import uuid4

from editor.contracts import CliError
from editor.plan.validation import read_workdir_plans
from editor.workdir import MAX_PLANS
from tests.support import make_directory_link, remove_directory_link, remove_tree


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
COMMANDS = {
    "validate": ("plan", "validate"),
    "approve": ("approve",),
    "preview": ("render", "preview"),
    "full": ("render", "full"),
    "proxy": ("proxy", "build"),
}


def run_cli(*arguments: str) -> tuple[int, dict]:
    """Executa `python -m editor` em processo separado e devolve (exit code, envelope JSON)."""

    result = subprocess.run(
        [sys.executable, "-m", "editor", *arguments, "--json"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


@contextmanager
def workdir_tempdir() -> Iterator[Path]:
    """Cria um trabalho descartável com o `plan.json` e as fontes do fixture na raiz."""

    workdir = PROJECT_ROOT / f"tmp-source-id-conflict-{uuid4().hex}"
    workdir.mkdir()
    try:
        shutil.copy2(WORKFLOW_DIR / "plan.json", workdir / "plan.json")
        shutil.copytree(WORKFLOW_DIR / "sources", workdir / "sources")
        yield workdir
    finally:
        remove_tree(workdir)


def add_plan(workdir: Path, name: str, *, main_path: str = "sources/main.mp4") -> Path:
    """Cria `plans/<nome>/plan.json` igual ao da raiz, com a fonte `main` apontando para `main_path`."""

    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    for source in document["sources"]:
        if source["id"] == "main":
            source["path"] = main_path
    directory = workdir / "plans" / name
    directory.mkdir(parents=True)
    (directory / "plan.json").write_text(json.dumps(document), encoding="utf-8")
    return directory


def snapshot(workdir: Path) -> dict[str, tuple]:
    """Fotografa nomes, tamanhos e `mtime_ns` de tudo sob o trabalho, sem seguir links, para provar que nada foi gravado."""

    state: dict[str, tuple] = {}
    for current, directories, files in os.walk(workdir, followlinks=False):
        for name in directories:
            state[os.path.relpath(os.path.join(current, name), workdir)] = ("dir",)
        for name in files:
            path = os.path.join(current, name)
            metadata = os.stat(path)
            state[os.path.relpath(path, workdir)] = (metadata.st_size, metadata.st_mtime_ns)
    return state


def add_ghost_plan(workdir: Path, name: str, *paths: str) -> None:
    """Cria `plans/<nome>/plan.json` que declara o id `ghost` uma vez para cada caminho em `paths`."""

    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    document["sources"].extend({"id": "ghost", "kind": "video", "path": path} for path in paths)
    directory = workdir / "plans" / name
    directory.mkdir(parents=True)
    (directory / "plan.json").write_text(json.dumps(document), encoding="utf-8")


def make_junction(link: Path, target: Path) -> None:
    """Cria uma junction do Windows (reparse point) sem shell intermediário."""

    make_directory_link(link, target)


class SourceIdConflictTests(unittest.TestCase):
    """A11: o mesmo `source_id` com arquivos diferentes entre planos recusa o comando sem gravar."""

    def conflicting_workdir(self, workdir: Path) -> None:
        """Faz `plans/x` declarar `main` como outro arquivo (cópia com bytes iguais, identidade diferente)."""

        shutil.copy2(workdir / "sources" / "main.mp4", workdir / "sources" / "other-main.mp4")
        add_plan(workdir, "x", main_path="sources/other-main.mp4")

    def assert_conflict(self, workdir: Path, command: tuple[str, ...], *extra: str) -> None:
        """Confere `SOURCE_ID_CONFLICT`, exit 5, mensagem sem caminho e nenhuma gravação no trabalho."""

        before = snapshot(workdir)
        code, payload = run_cli(*command, "--workdir", str(workdir), *extra)
        self.assertEqual(code, 5, payload)
        self.assertEqual(payload["error"]["code"], "SOURCE_ID_CONFLICT")
        self.assertEqual(payload["error"]["exit_code"], 5)
        self.assertNotIn(str(workdir), payload["error"]["message"])
        self.assertNotIn("other-main", payload["error"]["message"])
        self.assertEqual(snapshot(workdir), before)

    def test_a11_conflict_between_root_and_extra_plan_refuses_every_command(self) -> None:
        """Os cinco comandos recusam o conflito raiz x `plans/x`, com e sem `--plan`, sem criar nem alterar arquivo."""

        with workdir_tempdir() as workdir:
            self.conflicting_workdir(workdir)
            for label, command in COMMANDS.items():
                with self.subTest(command=label, plan="root"):
                    self.assert_conflict(workdir, command)
                with self.subTest(command=label, plan="x"):
                    self.assert_conflict(workdir, command, "--plan", "x")

    def test_repeated_id_inside_one_plan_does_not_hide_the_conflict_with_another(self) -> None:
        """`ghost` repetido em `plans/x` (main e other-main) e usado em `plans/y` (main): toda ocorrência é comparada."""

        with workdir_tempdir() as workdir:
            shutil.copy2(workdir / "sources" / "main.mp4", workdir / "sources" / "other-main.mp4")
            add_ghost_plan(workdir, "x", "sources/main.mp4", "sources/other-main.mp4")
            add_ghost_plan(workdir, "y", "sources/main.mp4")
            self.assert_conflict(workdir, COMMANDS["validate"])
            self.assert_conflict(workdir, COMMANDS["validate"], "--plan", "y")

    def test_repeated_id_with_different_files_only_inside_one_plan_is_not_a_conflict_here(self) -> None:
        """Sem outro plano usando o id, a divergência dentro de um plano só é `PLAN_INVALID` dele, não conflito."""

        with workdir_tempdir() as workdir:
            shutil.copy2(workdir / "sources" / "main.mp4", workdir / "sources" / "other-main.mp4")
            add_ghost_plan(workdir, "x", "sources/main.mp4", "sources/other-main.mp4")
            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertNotIn("unreadable_plans", payload["data"])

    def test_same_file_with_the_same_id_is_not_a_conflict(self) -> None:
        """Mesma fonte referenciada por caminhos diferentes (inclusive hard link) tem a mesma identidade: sem conflito, sem aviso."""

        with workdir_tempdir() as workdir:
            os.link(workdir / "sources" / "main.mp4", workdir / "sources" / "linked-main.mp4")
            add_plan(workdir, "same")
            add_plan(workdir, "linked", main_path="sources/linked-main.mp4")
            for plan in (None, "same", "linked"):
                with self.subTest(plan=plan):
                    arguments = ("--plan", plan) if plan else ()
                    code, payload = run_cli("plan", "validate", "--workdir", str(workdir), *arguments)
                    self.assertEqual(code, 0, payload)
                    self.assertNotIn("unreadable_plans", payload["data"])

    def test_without_plans_folder_the_command_is_the_legacy_one(self) -> None:
        """Sem `plans/` o comando é o da 2.2.1: nenhum campo novo no envelope e nada criado."""

        with workdir_tempdir() as workdir:
            before = snapshot(workdir)
            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertNotIn("unreadable_plans", payload["data"])
            self.assertEqual(snapshot(workdir), before)


class UnreadablePlansTests(unittest.TestCase):
    """A12: plano ilegível em outra pasta avisa em `unreadable_plans`; sem ilegível o campo não existe."""

    def test_a12_unreadable_extra_plan_warns_in_every_command(self) -> None:
        """validate, approve, preview, full e proxy build seguem e listam `plans/bad/plan.json`."""

        with workdir_tempdir() as workdir:
            bad = workdir / "plans" / "bad"
            bad.mkdir(parents=True)
            (bad / "plan.json").write_text("{não é json", encoding="utf-8")
            expected = ["plans/bad/plan.json"]

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], expected)

            code, payload = run_cli("approve", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], expected)

            code, payload = run_cli("render", "preview", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], expected)

            code, payload = run_cli("render", "full", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], expected)

            code, payload = run_cli("proxy", "build", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], expected)

    def test_unreadable_root_plan_warns_when_another_plan_is_chosen(self) -> None:
        """Com `--plan a`, o `plan.json` ilegível da raiz avisa como `plan.json`; um plano válido nunca bloqueia."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            (workdir / "plan.json").write_text("[]", encoding="utf-8")

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], ["plan.json"])
            self.assertEqual(payload["data"]["relative_plan_path"], "plans/a/plan.json")

    def test_extra_plan_with_unresolvable_source_is_unreadable_not_blocking(self) -> None:
        """Plano extra cujo `plan.json` lê, mas cuja fonte não existe, não tem identidade comparável: avisa e segue."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "ghost", main_path="sources/nao-existe.mp4")

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))

            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], ["plans/ghost/plan.json"])

    def test_a12_extra_plan_with_reserved_source_id_is_unreadable_and_never_blocks(self) -> None:
        """A12: `plans/x` com `source_id` reservado do Windows é ilegível na leitura única: avisa e não bloqueia os demais."""

        with workdir_tempdir() as workdir:
            directory = add_plan(workdir, "x")
            plan_path = directory / "plan.json"
            plan_path.write_text(plan_path.read_text(encoding="utf-8").replace('"main"', '"nul"'), encoding="utf-8")

            scan = read_workdir_plans(workdir)
            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))

            self.assertEqual(scan.unreadable, ("plans/x/plan.json",))
            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], ["plans/x/plan.json"])

    def test_scan_keeps_the_resolvable_sources_of_an_unreadable_plan_apart(self) -> None:
        """Plano com uma fonte quebrada é ilegível, mas as fontes que resolvem ficam em `partial_sources` (proteção de arquivos)."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "ghost", main_path="sources/nao-existe.mp4")
            (workdir / "plans" / "garbage").mkdir()
            (workdir / "plans" / "garbage" / "plan.json").write_text("nope", encoding="utf-8")

            scan = read_workdir_plans(workdir)

            self.assertEqual(scan.unreadable, ("plans/garbage/plan.json", "plans/ghost/plan.json"))
            self.assertEqual(list(scan.sources), ["plan.json"])
            self.assertEqual(list(scan.partial_sources), ["plans/ghost/plan.json"])
            self.assertEqual(
                [item.path for item in scan.partial_sources["plans/ghost/plan.json"]],
                [workdir / "sources" / "broll.mp4", workdir / "sources" / "music.mp3"],
            )

    def test_partial_sources_of_an_unreadable_plan_never_cause_a_conflict(self) -> None:
        """Plano ilegível só avisa: o `main` dele aponta outro arquivo, mas há uma fonte quebrada e nada é comparado."""

        with workdir_tempdir() as workdir:
            shutil.copy2(workdir / "sources" / "main.mp4", workdir / "sources" / "other-main.mp4")
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            for source in document["sources"]:
                if source["id"] == "main":
                    source["path"] = "sources/other-main.mp4"
            document["sources"].append({"id": "ghost", "kind": "video", "path": "sources/nao-existe.mp4"})
            directory = workdir / "plans" / "x"
            directory.mkdir(parents=True)
            (directory / "plan.json").write_text(json.dumps(document), encoding="utf-8")

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))

            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["unreadable_plans"], ["plans/x/plan.json"])

    def test_absent_root_plan_json_is_not_unreadable(self) -> None:
        """`plan.json` ausente na raiz não é ilegível: com `--plan a` o campo nem aparece."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            (workdir / "plan.json").unlink()

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, payload)
            self.assertNotIn("unreadable_plans", payload["data"])

    def test_scan_returns_sources_per_plan_and_the_unreadable_list(self) -> None:
        """A leitura única devolve, por plano, as fontes resolvidas contra a raiz e a lista de ilegíveis, na ordem."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "b")
            add_plan(workdir, "a")
            (workdir / "plans" / "c").mkdir()
            (workdir / "plans" / "c" / "plan.json").write_text("nope", encoding="utf-8")

            scan = read_workdir_plans(workdir)

            self.assertEqual(list(scan.sources), ["plan.json", "plans/a/plan.json", "plans/b/plan.json"])
            self.assertEqual(scan.unreadable, ("plans/c/plan.json",))
            self.assertEqual(
                [(item.source_id, item.path) for item in scan.sources["plans/a/plan.json"]],
                [
                    ("main", workdir / "sources" / "main.mp4"),
                    ("broll-01", workdir / "sources" / "broll.mp4"),
                    ("music-01", workdir / "sources" / "music.mp3"),
                ],
            )

    def test_scan_without_plans_reads_only_the_root(self) -> None:
        """Sem `plans/` a leitura traz só a raiz e não cria nada."""

        with workdir_tempdir() as workdir:
            before = snapshot(workdir)
            scan = read_workdir_plans(workdir)
            self.assertEqual(list(scan.sources), ["plan.json"])
            self.assertEqual(scan.unreadable, ())
            self.assertEqual(snapshot(workdir), before)

    def test_scan_refuses_more_than_the_limit_of_plans(self) -> None:
        """A leitura recusa `plans/` inseguro com `WORKDIR_INVALID`, sem varrer os planos."""

        with workdir_tempdir() as workdir:
            for number in range(MAX_PLANS + 1):
                directory = workdir / "plans" / f"p{number:03d}"
                directory.mkdir(parents=True)
                (directory / "plan.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(CliError) as raised:
                read_workdir_plans(workdir)
            self.assertEqual(raised.exception.code, "WORKDIR_INVALID")


class PlansFolderRefusalTests(unittest.TestCase):
    """A5 e A6: `plans/` linkado ou com 101 planos recusa os cinco comandos com ou sem `--plan`, sem gravar."""

    def assert_invalid_root_plan_does_not_mask(self, workdir: Path, plan_with_junction: str) -> None:
        """Com o `plan.json` da raiz inválido, a recusa de `plans/` continua sendo `WORKDIR_INVALID`, não `PLAN_INVALID`."""

        (workdir / "plan.json").write_text("{}", encoding="utf-8")
        self.assert_workdir_invalid(workdir, None)
        self.assert_workdir_invalid(workdir, plan_with_junction)

    def assert_workdir_invalid(self, workdir: Path, plan: str | None) -> None:
        """Roda os cinco comandos e confere `WORKDIR_INVALID`, exit 5, mensagem sem caminho e nenhuma gravação."""

        before = snapshot(workdir)
        for label, command in COMMANDS.items():
            with self.subTest(command=label, plan=plan):
                arguments = ("--plan", plan) if plan else ()
                code, payload = run_cli(*command, "--workdir", str(workdir), *arguments)
                self.assertEqual(code, 5, payload)
                self.assertEqual(payload["error"]["code"], "WORKDIR_INVALID")
                self.assertEqual(payload["error"]["exit_code"], 5)
                self.assertNotIn(str(workdir), payload["error"]["message"])
        self.assertEqual(snapshot(workdir), before)

    def test_a5_junction_as_plans_folder_is_refused_with_and_without_plan(self) -> None:
        """`plans/` é junction: `WORKDIR_INVALID` sem ler o plano nem gravar, inclusive sem `--plan`."""

        with workdir_tempdir() as workdir:
            target = workdir / "real-plans"
            (target / "a").mkdir(parents=True)
            shutil.copy2(workdir / "plan.json", target / "a" / "plan.json")
            make_junction(workdir / "plans", target)
            try:
                self.assert_workdir_invalid(workdir, None)
                self.assert_workdir_invalid(workdir, "a")
                self.assert_invalid_root_plan_does_not_mask(workdir, "a")
            finally:
                remove_directory_link(workdir / "plans")

    def test_a5_junction_as_plan_folder_is_refused_with_and_without_plan(self) -> None:
        """`plans/<nome>` é junction: recusa também sem `--plan`, na varredura de `plans/`."""

        with workdir_tempdir() as workdir:
            real = workdir / "real-plan"
            real.mkdir()
            shutil.copy2(workdir / "plan.json", real / "plan.json")
            (workdir / "plans").mkdir()
            make_junction(workdir / "plans" / "a", real)
            try:
                self.assert_workdir_invalid(workdir, None)
                self.assert_workdir_invalid(workdir, "a")
                self.assert_invalid_root_plan_does_not_mask(workdir, "a")
            finally:
                remove_directory_link(workdir / "plans" / "a")

    def test_a6_more_than_the_limit_of_plans_is_refused_with_and_without_plan(self) -> None:
        """`plans/` com 101 planos: `WORKDIR_INVALID` sem gravar; com exatamente 100 o comando segue."""

        with workdir_tempdir() as workdir:
            for number in range(MAX_PLANS):
                directory = workdir / "plans" / f"p{number:03d}"
                directory.mkdir(parents=True)
                shutil.copy2(workdir / "plan.json", directory / "plan.json")

            code, payload = run_cli("plan", "validate", "--workdir", str(workdir))
            self.assertEqual(code, 0, payload)
            self.assertNotIn("unreadable_plans", payload["data"])

            directory = workdir / "plans" / f"p{MAX_PLANS:03d}"
            directory.mkdir()
            shutil.copy2(workdir / "plan.json", directory / "plan.json")
            self.assert_workdir_invalid(workdir, None)
            self.assert_workdir_invalid(workdir, "p000")
            self.assert_invalid_root_plan_does_not_mask(workdir, "p000")


if __name__ == "__main__":
    unittest.main()
