"""Testes do resolvedor de plano (`resolve_plan`), da listagem de `plans/` e dos layouts por plano.

Cobre a raiz idêntica à 2.2.1, o nome válido, cada classe de nome inválido ou reservado, a pasta ausente,
junctions em `plans/` e em `plans/<nome>`, o teto de 100 planos e a ausência de qualquer escrita nas recusas.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import unittest
from uuid import uuid4

from editor.contracts import CliError, EXIT_CODES
from editor.workdir import (
    MAX_PLANS,
    RESERVED_WINDOWS_NAMES,
    ResolvedPlan,
    list_plan_names,
    prepare_approval_layout,
    prepare_full_layout,
    prepare_preview_layout,
    relative_artifact_path,
    resolve_plan,
)
from tests.support import make_directory_link, remove_directory_link, remove_tree


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def workdir_tempdir() -> Iterator[Path]:
    """Cria um trabalho descartável dentro do workspace e o remove ao fim, sem seguir junctions."""

    workdir = PROJECT_ROOT / f"tmp-plan-layout-{uuid4().hex}"
    workdir.mkdir()
    try:
        yield workdir
    finally:
        remove_tree(workdir)


def make_plan(workdir: Path, name: str) -> Path:
    """Cria `plans/<nome>/plan.json` mínimo e devolve a pasta do plano."""

    directory = workdir / "plans" / name
    directory.mkdir(parents=True)
    (directory / "plan.json").write_text("{}", encoding="utf-8")
    return directory


def make_junction(link: Path, target: Path) -> None:
    """Cria uma junction do Windows (reparse point) sem shell intermediário."""

    make_directory_link(link, target)


def snapshot(workdir: Path) -> list[str]:
    """Lista todo caminho do trabalho sem seguir links, para provar que a recusa não gravou nada."""

    found: list[str] = []
    for current, directories, files in os.walk(workdir, followlinks=False):
        for name in (*directories, *files):
            found.append(os.path.relpath(os.path.join(current, name), workdir))
    return sorted(found)


class ResolvePlanTests(unittest.TestCase):
    """Resolução da raiz e de `plans/<nome>/`, com as recusas de nome, ausência e link."""

    def test_root_is_identical_to_the_legacy_layout(self) -> None:
        """Sem nome o plano aponta para a raiz e o caminho relativo é `plan.json`, sem exigir `plan.json`."""

        with workdir_tempdir() as workdir:
            plan = resolve_plan(workdir)
            self.assertIsInstance(plan, ResolvedPlan)
            self.assertEqual(plan.root, workdir)
            self.assertEqual(plan.directory, workdir)
            self.assertEqual(plan.plan, workdir / "plan.json")
            self.assertEqual(plan.approval, workdir / "approval.json")
            self.assertEqual(plan.preview, workdir / "preview.mp4")
            self.assertEqual(plan.full, workdir / "full.mp4")
            self.assertEqual(plan.relative_plan_path, "plan.json")
            self.assertEqual(snapshot(workdir), [])

    def test_valid_name_resolves_to_the_plan_directory(self) -> None:
        """Nome válido aponta todos os artefatos para `plans/<nome>/` e mantém a raiz do trabalho."""

        with workdir_tempdir() as workdir:
            directory = make_plan(workdir, "a-1_b")
            plan = resolve_plan(workdir, "a-1_b")
            self.assertEqual(plan.root, workdir)
            self.assertEqual(plan.directory, directory)
            self.assertEqual(plan.plan, directory / "plan.json")
            self.assertEqual(plan.approval, directory / "approval.json")
            self.assertEqual(plan.preview, directory / "preview.mp4")
            self.assertEqual(plan.full, directory / "full.mp4")
            self.assertEqual(plan.relative_plan_path, "plans/a-1_b/plan.json")

    def test_invalid_names_are_refused_before_touching_the_disk(self) -> None:
        """Cada classe de nome inválido sai com `PLAN_NAME_INVALID` e exit 2, mesmo com trabalho inexistente."""

        invalid = [
            "",
            "..",
            ".",
            "a/b",
            "a\\b",
            "A",
            "Plano",
            "-a",
            "_a",
            "a b",
            "a.b",
            "a" * 65,
            "con",
            "nul",
            "aux",
            "prn",
            "com0",
            "com1",
            "com9",
            "lpt0",
            "lpt9",
            "plano\x00",
            "a\n",
        ]
        missing_workdir = PROJECT_ROOT / f"tmp-plan-layout-missing-{uuid4().hex}"
        for name in invalid:
            with self.subTest(name=name):
                with self.assertRaises(CliError) as raised:
                    resolve_plan(missing_workdir, name)
                self.assertEqual(raised.exception.code, "PLAN_NAME_INVALID")
                self.assertEqual(raised.exception.exit_code, EXIT_CODES["ARGUMENT"])
                self.assertNotIn(str(missing_workdir), raised.exception.message)
        self.assertFalse(missing_workdir.exists())

    def test_every_reserved_windows_name_is_refused(self) -> None:
        """A denylist cobre con, prn, aux, nul, com0..com9 e lpt0..lpt9 e nada além disso."""

        self.assertEqual(len(RESERVED_WINDOWS_NAMES), 4 + 10 + 10)
        for name in sorted(RESERVED_WINDOWS_NAMES):
            with self.subTest(name=name):
                with self.assertRaises(CliError) as raised:
                    resolve_plan(PROJECT_ROOT, name)
                self.assertEqual(raised.exception.code, "PLAN_NAME_INVALID")

    def test_missing_plans_folder_directory_or_plan_json_is_not_found(self) -> None:
        """Sem `plans/`, sem a pasta ou sem `plan.json` o plano não existe (`PLAN_NOT_FOUND`, exit 5), sem gravar."""

        with workdir_tempdir() as workdir:
            self.assert_not_found(workdir, "a")
            self.assertFalse((workdir / "plans").exists())

            (workdir / "plans").mkdir()
            self.assert_not_found(workdir, "a")

            (workdir / "plans" / "a").mkdir()
            self.assert_not_found(workdir, "a")
            self.assertEqual(snapshot(workdir), ["plans", os.path.join("plans", "a")])

    def assert_not_found(self, workdir: Path, name: str) -> None:
        """Confere que a resolução recusa com `PLAN_NOT_FOUND` e a mensagem não vaza caminho."""

        with self.assertRaises(CliError) as raised:
            resolve_plan(workdir, name)
        self.assertEqual(raised.exception.code, "PLAN_NOT_FOUND")
        self.assertEqual(raised.exception.exit_code, EXIT_CODES["STATE"])
        self.assertNotIn(str(workdir), raised.exception.message)

    def test_missing_workdir_is_workdir_invalid(self) -> None:
        """Nome válido em trabalho inexistente continua sendo `WORKDIR_INVALID`."""

        with self.assertRaises(CliError) as raised:
            resolve_plan(PROJECT_ROOT / f"tmp-plan-layout-missing-{uuid4().hex}", "a")
        self.assertEqual(raised.exception.code, "WORKDIR_INVALID")

    def test_junction_as_plans_folder_is_refused(self) -> None:
        """`plans/` linkado nunca é seguido: `WORKDIR_INVALID` (exit 5) sem ler o destino do link."""

        with workdir_tempdir() as workdir:
            elsewhere = workdir / "elsewhere"
            make_plan(elsewhere, "a")
            make_junction(workdir / "plans", elsewhere / "plans")
            try:
                with self.assertRaises(CliError) as raised:
                    resolve_plan(workdir, "a")
                self.assertEqual(raised.exception.code, "WORKDIR_INVALID")
                self.assertEqual(raised.exception.exit_code, EXIT_CODES["STATE"])
                self.assertNotIn(str(workdir), raised.exception.message)
            finally:
                remove_directory_link(workdir / "plans")

    def test_junction_as_plan_directory_is_refused(self) -> None:
        """`plans/<nome>` linkado nunca é seguido: `WORKDIR_INVALID` (exit 5)."""

        with workdir_tempdir() as workdir:
            real = workdir / "real"
            real.mkdir()
            (real / "plan.json").write_text("{}", encoding="utf-8")
            (workdir / "plans").mkdir()
            make_junction(workdir / "plans" / "a", real)
            try:
                with self.assertRaises(CliError) as raised:
                    resolve_plan(workdir, "a")
                self.assertEqual(raised.exception.code, "WORKDIR_INVALID")
                self.assertEqual(raised.exception.exit_code, EXIT_CODES["STATE"])
            finally:
                remove_directory_link(workdir / "plans" / "a")


class ListPlanNamesTests(unittest.TestCase):
    """Listagem de `plans/` com as mesmas recusas e o teto de planos."""

    def test_missing_plans_folder_lists_nothing_and_creates_nothing(self) -> None:
        """Sem `plans/` a lista é vazia, sem erro e sem criar a pasta."""

        with workdir_tempdir() as workdir:
            self.assertEqual(list_plan_names(workdir), [])
            self.assertFalse((workdir / "plans").exists())
            self.assertEqual(snapshot(workdir), [])

    def test_lists_only_plan_folders_in_order(self) -> None:
        """Lista só pastas com nome válido e `plan.json`, ordenadas; arquivo solto, nome fora do padrão e pasta vazia ficam de fora."""

        with workdir_tempdir() as workdir:
            make_plan(workdir, "b")
            make_plan(workdir, "a")
            (workdir / "plans" / "vazia").mkdir()
            (workdir / "plans" / "Maiuscula").mkdir()
            (workdir / "plans" / "Maiuscula" / "plan.json").write_text("{}", encoding="utf-8")
            make_plan(workdir, "con")
            (workdir / "plans" / "solto.txt").write_text("x", encoding="utf-8")
            self.assertEqual(list_plan_names(workdir), ["a", "b"])

    def test_plan_json_unreadable_still_counts_as_plan(self) -> None:
        """Um `plan.json` com conteúdo inválido continua sendo plano; quem o lê decide o aviso."""

        with workdir_tempdir() as workdir:
            directory = make_plan(workdir, "a")
            (directory / "plan.json").write_text("{não é json", encoding="utf-8")
            self.assertEqual(list_plan_names(workdir), ["a"])

    def test_exactly_the_limit_is_accepted(self) -> None:
        """100 planos passam."""

        with workdir_tempdir() as workdir:
            for number in range(MAX_PLANS):
                make_plan(workdir, f"p{number:03d}")
            self.assertEqual(len(list_plan_names(workdir)), MAX_PLANS)

    def test_one_above_the_limit_is_refused_without_writing(self) -> None:
        """101 planos recusam com `WORKDIR_INVALID` (exit 5) e nada é gravado pela listagem."""

        with workdir_tempdir() as workdir:
            for number in range(MAX_PLANS + 1):
                make_plan(workdir, f"p{number:03d}")
            before = snapshot(workdir)
            with self.assertRaises(CliError) as raised:
                list_plan_names(workdir)
            self.assertEqual(raised.exception.code, "WORKDIR_INVALID")
            self.assertEqual(raised.exception.exit_code, EXIT_CODES["STATE"])
            self.assertEqual(snapshot(workdir), before)

    def test_junction_as_plans_folder_is_refused(self) -> None:
        """`plans/` linkado recusa a listagem sem seguir o link."""

        with workdir_tempdir() as workdir:
            make_plan(workdir / "elsewhere", "a")
            make_junction(workdir / "plans", workdir / "elsewhere" / "plans")
            try:
                with self.assertRaises(CliError) as raised:
                    list_plan_names(workdir)
                self.assertEqual(raised.exception.code, "WORKDIR_INVALID")
                self.assertEqual(raised.exception.exit_code, EXIT_CODES["STATE"])
            finally:
                remove_directory_link(workdir / "plans")

    def test_junction_as_plan_entry_is_refused(self) -> None:
        """Uma entrada de `plans/` linkada recusa a listagem inteira, qualquer que seja o nome dela."""

        with workdir_tempdir() as workdir:
            make_plan(workdir, "ok")
            real = workdir / "real"
            real.mkdir()
            make_junction(workdir / "plans" / "Linkada", real)
            try:
                with self.assertRaises(CliError) as raised:
                    list_plan_names(workdir)
                self.assertEqual(raised.exception.code, "WORKDIR_INVALID")
            finally:
                remove_directory_link(workdir / "plans" / "Linkada")


class PlanLayoutTests(unittest.TestCase):
    """Os `prepare_*_layout` gravam no destino do plano e mantêm o `.tmp` compartilhado da raiz."""

    def test_root_layouts_keep_the_legacy_destinations(self) -> None:
        """Com o caminho da raiz (assinatura antiga) os destinos e os relativos são os da 2.2.1."""

        with workdir_tempdir() as workdir:
            preview = prepare_preview_layout(workdir)
            full = prepare_full_layout(workdir)
            approval = prepare_approval_layout(workdir)
            self.assertEqual(preview.destination, workdir / "preview.mp4")
            self.assertEqual(full.destination, workdir / "full.mp4")
            self.assertEqual(approval.destination, workdir / "approval.json")
            for layout in (preview, full, approval):
                self.assertEqual(layout.root, workdir)
                self.assertEqual(layout.temporary, workdir / ".tmp")
            self.assertEqual(relative_artifact_path(approval), "approval.json")

    def test_plan_layouts_write_into_the_plan_directory_with_the_root_tmp(self) -> None:
        """Com o plano resolvido os destinos ficam em `plans/<nome>/` e o `.tmp` continua o da raiz."""

        with workdir_tempdir() as workdir:
            directory = make_plan(workdir, "a")
            plan = resolve_plan(workdir, "a")
            preview = prepare_preview_layout(plan)
            full = prepare_full_layout(plan)
            approval = prepare_approval_layout(plan)
            self.assertEqual(preview.destination, directory / "preview.mp4")
            self.assertEqual(full.destination, directory / "full.mp4")
            self.assertEqual(approval.destination, directory / "approval.json")
            for layout in (preview, full, approval):
                self.assertEqual(layout.root, workdir)
                self.assertEqual(layout.temporary, workdir / ".tmp")
            self.assertEqual(relative_artifact_path(approval), "plans/a/approval.json")
            self.assertEqual(relative_artifact_path(full), "plans/a/full.mp4")
            self.assertFalse((directory / ".tmp").exists())


if __name__ == "__main__":
    unittest.main()
