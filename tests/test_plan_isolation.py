"""Prova pela CLI real do isolamento por plano (`--plan`): resolução, aprovação e artefatos de cada plano.

Cada teste monta um trabalho `tmp-plan-isolation-<uuid>` copiado de `tests/fixtures/workflow` (só `plan.json` e
`sources/`), com a raiz e, quando preciso, `plans/a` e `plans/b`. As fontes dos planos extras são relativas à
raiz (`sources/main.mp4`). A prova de que nada vazou é comparar bytes e `mtime_ns` da raiz e de cada plano
antes e depois do comando, ignorando só `.tmp`, o staging compartilhado.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from uuid import uuid4

from tests.support import remove_tree


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
ENVELOPE_COMMANDS = {
    "validate": ("plan", "validate"),
    "approve": ("approve",),
    "preview": ("render", "preview"),
    "full": ("render", "full"),
    "proxy": ("proxy", "build"),
}


# Chaves de `data` que cada comando devolvia na 2.2.1 (commit 5cf70e2, lidas de `_validate_loaded_plan`, `_approve`,
# `render_preview`, `render_full` e `build_proxies`), para o fixture `workflow` (sem `captions`). Sem `--plan` o envelope
# tem de ser exatamente este: qualquer campo novo (por exemplo `unreadable_plans: []`) quebra A1.
LEGACY_ENVELOPE_KEYS = {"ok", "schema_version", "command", "data"}
LEGACY_DATA_KEYS = {
    "validate": {
        "plan_path", "relative_plan_path", "schema_version", "plan_sha256", "canonical_json", "source_count",
        "segment_count", "cut_count", "layer_count", "profile", "sources", "audio_processing", "timeline",
    },
    # O plano do fixture tem texto: desde a 2.14.0 o registro vincula as fontes tipográficas (`fonts`) e os `.cube` (`luts`).
    "approve": {"artifact_path", "relative_artifact_path", "approved_at", "plan_sha256", "sources", "fonts", "luts"},
    "preview": {
        "artifact_path", "relative_artifact_path", "plan_sha256", "duration_seconds", "timeline_duration_seconds",
        "source_count", "segment_count", "cut_count", "layer_count", "profile", "video", "audio", "decode", "proxy",
    },
    "full": {
        "artifact_path", "relative_artifact_path", "plan_sha256", "timeline_duration_seconds", "duration_seconds",
        "approval", "source_count", "segment_count", "cut_count", "layer_count", "profile", "video", "audio", "decode",
    },
    "proxy": {"proxies"},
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

    workdir = PROJECT_ROOT / f"tmp-plan-isolation-{uuid4().hex}"
    workdir.mkdir()
    try:
        shutil.copy2(WORKFLOW_DIR / "plan.json", workdir / "plan.json")
        shutil.copytree(WORKFLOW_DIR / "sources", workdir / "sources")
        yield workdir
    finally:
        remove_tree(workdir)


def add_plan(workdir: Path, name: str, text: str | None = None) -> Path:
    """Cria `plans/<nome>/plan.json` com as mesmas fontes relativas à raiz; `text` diferencia o plano."""

    document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
    if text is not None:
        document["layers"][0]["text"] = text
    directory = workdir / "plans" / name
    directory.mkdir(parents=True)
    (directory / "plan.json").write_text(json.dumps(document), encoding="utf-8")
    return directory


def tree_state(base: Path, *, ignore: tuple[str, ...] = (".tmp",)) -> dict[str, tuple]:
    """Fotografa bytes e `mtime_ns` de todo arquivo sob `base` (e as pastas), sem seguir links e sem `ignore`."""

    state: dict[str, tuple] = {}
    for current, directories, files in os.walk(base, followlinks=False):
        directories[:] = [name for name in directories if name not in ignore or Path(current) != base]
        for name in directories:
            state[os.path.relpath(os.path.join(current, name), base)] = ("dir",)
        for name in files:
            path = Path(current) / name
            state[os.path.relpath(path, base)] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mtime_ns,
            )
    return state


def changed_paths(before: dict[str, tuple], after: dict[str, tuple]) -> set[str]:
    """Caminhos criados, removidos ou alterados entre duas fotografias."""

    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


class PlanResolutionTests(unittest.TestCase):
    """A1 a A4: sem `--plan` igual à 2.2.1, com `--plan` na pasta certa e as recusas de nome e de ausência."""

    def test_a1_commands_without_plan_keep_the_root_paths(self) -> None:
        """Sem `--plan` validate, approve, preview, full e proxy build resolvem a raiz e nunca criam `plans/`."""

        with workdir_tempdir() as workdir:
            base = ["--workdir", str(workdir)]

            code, validated = run_cli("plan", "validate", *base)
            self.assertEqual(code, 0, validated)
            self.assertEqual(set(validated["data"]), LEGACY_DATA_KEYS["validate"])
            self.assertEqual(validated["data"]["relative_plan_path"], "plan.json")
            self.assertEqual(Path(validated["data"]["plan_path"]), workdir / "plan.json")

            code, approved = run_cli("approve", *base)
            self.assertEqual(code, 0, approved)
            self.assertEqual(set(approved["data"]), LEGACY_DATA_KEYS["approve"])
            self.assertEqual(approved["data"]["relative_artifact_path"], "approval.json")
            self.assertEqual(approved["data"]["plan_sha256"], validated["data"]["plan_sha256"])

            code, preview = run_cli("render", "preview", *base)
            self.assertEqual(code, 0, preview)
            self.assertEqual(set(preview["data"]), LEGACY_DATA_KEYS["preview"])
            self.assertEqual(preview["data"]["relative_artifact_path"], "preview.mp4")

            code, full = run_cli("render", "full", *base)
            self.assertEqual(code, 0, full)
            self.assertEqual(set(full["data"]), LEGACY_DATA_KEYS["full"])
            self.assertEqual(full["data"]["relative_artifact_path"], "full.mp4")

            code, proxy = run_cli("proxy", "build", *base)
            self.assertEqual(code, 0, proxy)
            self.assertEqual(set(proxy["data"]), LEGACY_DATA_KEYS["proxy"])
            for envelope in (validated, approved, preview, full, proxy):
                self.assertEqual(set(envelope), LEGACY_ENVELOPE_KEYS)
                self.assertNotIn("unreadable_plans", envelope["data"])

            self.assertFalse((workdir / "plans").exists())
            self.assertTrue((workdir / "approval.json").is_file())
            self.assertTrue((workdir / "preview.mp4").is_file())
            self.assertTrue((workdir / "full.mp4").is_file())

    def test_a2_plan_resolves_its_folder_and_sources_against_the_root(self) -> None:
        """`--plan a` valida `plans/a/plan.json` e resolve a fonte relativa contra a raiz, também no atalho."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            for arguments in (("plan", "validate"), ("validate",)):
                with self.subTest(arguments=arguments):
                    code, payload = run_cli(*arguments, "--workdir", str(workdir), "--plan", "a")
                    self.assertEqual(code, 0, payload)
                    data = payload["data"]
                    self.assertEqual(payload["command"], "plan validate")
                    self.assertEqual(data["relative_plan_path"], "plans/a/plan.json")
                    self.assertEqual(Path(data["plan_path"]), workdir / "plans" / "a" / "plan.json")
                    self.assertEqual(Path(data["sources"][0]["path"]), workdir / "sources" / "main.mp4")

    def test_a3_invalid_names_are_refused_with_exit_2_without_touching_the_disk(self) -> None:
        """Nome fora do padrão, `..`, maiúscula, `com1`, `nul` ou 65 caracteres: `PLAN_NAME_INVALID`, exit 2, nada gravado."""

        names = ["../x", "..", "Upper", "com1", "nul", "a" * 65, ""]
        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            before = tree_state(workdir, ignore=())
            for name in names:
                for label, command in ENVELOPE_COMMANDS.items():
                    with self.subTest(name=name[:12], command=label):
                        code, payload = run_cli(*command, "--workdir", str(workdir), "--plan", name)
                        self.assertEqual(code, 2, payload)
                        self.assertFalse(payload["ok"])
                        self.assertEqual(payload["error"]["code"], "PLAN_NAME_INVALID")
                        self.assertEqual(payload["error"]["exit_code"], 2)
                        self.assertNotIn(str(workdir), payload["error"]["message"])
            self.assertEqual(changed_paths(before, tree_state(workdir, ignore=())), set())

    def test_a4_missing_folder_or_plan_json_is_not_found_with_exit_5(self) -> None:
        """Pasta ausente ou sem `plan.json`: `PLAN_NOT_FOUND`, exit 5, em todos os comandos e sem gravar."""

        with workdir_tempdir() as workdir:
            (workdir / "plans" / "vazio").mkdir(parents=True)
            before = tree_state(workdir, ignore=())
            for name in ("ausente", "vazio"):
                for label, command in ENVELOPE_COMMANDS.items():
                    with self.subTest(name=name, command=label):
                        code, payload = run_cli(*command, "--workdir", str(workdir), "--plan", name)
                        self.assertEqual(code, 5, payload)
                        self.assertEqual(payload["error"]["code"], "PLAN_NOT_FOUND")
                        self.assertNotIn(str(workdir), payload["error"]["message"])
            self.assertEqual(changed_paths(before, tree_state(workdir, ignore=())), set())


class PlanIsolationTests(unittest.TestCase):
    """A7 a A9: aprovação e full de um plano nunca gravam na raiz nem em outro plano."""

    def test_a7_approve_writes_only_the_chosen_plan_approval(self) -> None:
        """`approve --plan a` cria só `plans/a/approval.json`; a raiz e `plans/b` ficam intactos."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            add_plan(workdir, "b", text="Outro")
            before = tree_state(workdir)

            code, payload = run_cli("approve", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, payload)
            self.assertEqual(payload["data"]["relative_artifact_path"], "plans/a/approval.json")
            self.assertEqual(Path(payload["data"]["artifact_path"]), workdir / "plans" / "a" / "approval.json")
            after = tree_state(workdir)
            self.assertEqual(changed_paths(before, after), {os.path.join("plans", "a", "approval.json")})
            self.assertFalse((workdir / "approval.json").exists())
            record = json.loads((workdir / "plans" / "a" / "approval.json").read_text(encoding="utf-8"))
            plan_a = json.loads((workdir / "plans" / "a" / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(record["schema_version"], 3)
            self.assertEqual(record["plan_sha256"], payload["data"]["plan_sha256"])
            self.assertEqual([item["source_id"] for item in record["sources"]], [item["id"] for item in plan_a["sources"]])
            self.assertEqual(list((workdir / ".tmp").iterdir()), [])

    def test_a8_unapproved_plan_is_refused_even_with_other_approvals(self) -> None:
        """`a` e a raiz aprovados, `b` não: `render full --plan b` falha com `APPROVAL_REQUIRED` sem gravar em `b`."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            add_plan(workdir, "b", text="Outro")
            for arguments in (("--plan", "a"), ()):
                code, payload = run_cli("approve", "--workdir", str(workdir), *arguments)
                self.assertEqual(code, 0, payload)
            before = tree_state(workdir)

            code, payload = run_cli("render", "full", "--workdir", str(workdir), "--plan", "b")

            self.assertEqual(code, 5, payload)
            self.assertEqual(payload["error"]["code"], "APPROVAL_REQUIRED")
            self.assertEqual(changed_paths(before, tree_state(workdir)), set())
            self.assertFalse((workdir / "plans" / "b" / "full.mp4").exists())
            self.assertFalse((workdir / "full.mp4").exists())

    def test_a8_other_plan_approval_does_not_authorize_a_changed_plan(self) -> None:
        """A aprovação de `a` vale só para o plano de `a`: o plano de `b` com hash diferente não herda nada dela."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            directory_b = add_plan(workdir, "b", text="Outro")
            code, payload = run_cli("approve", "--workdir", str(workdir), "--plan", "a")
            self.assertEqual(code, 0, payload)
            # Copiar o registro de `a` para `b` à mão simula a aprovação de outro conteúdo: a full recusa.
            shutil.copy2(workdir / "plans" / "a" / "approval.json", directory_b / "approval.json")
            before = tree_state(workdir)

            code, payload = run_cli("render", "full", "--workdir", str(workdir), "--plan", "b")

            self.assertEqual(code, 5, payload)
            self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
            self.assertEqual(changed_paths(before, tree_state(workdir)), set())

    def test_a9_full_and_preview_write_only_into_the_approved_plan_folder(self) -> None:
        """`render full --plan a` grava só `plans/a/full.mp4`; a raiz e `b` ficam intactas, e a preview idem."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            add_plan(workdir, "b", text="Outro")
            code, payload = run_cli("approve", "--workdir", str(workdir), "--plan", "a")
            self.assertEqual(code, 0, payload)
            before = tree_state(workdir)

            code, full = run_cli("render", "full", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, full)
            self.assertEqual(full["data"]["relative_artifact_path"], "plans/a/full.mp4")
            self.assertEqual(Path(full["data"]["artifact_path"]), workdir / "plans" / "a" / "full.mp4")
            self.assertEqual(changed_paths(before, tree_state(workdir)), {os.path.join("plans", "a", "full.mp4")})

            before = tree_state(workdir)
            code, preview = run_cli("render", "preview", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, preview)
            self.assertEqual(preview["data"]["relative_artifact_path"], "plans/a/preview.mp4")
            self.assertEqual(changed_paths(before, tree_state(workdir)), {os.path.join("plans", "a", "preview.mp4")})
            for stray in ("full.mp4", "preview.mp4", "approval.json"):
                self.assertFalse((workdir / stray).exists(), stray)
            self.assertEqual(sorted(path.name for path in (workdir / "plans" / "b").iterdir()), ["plan.json"])

    def test_proxy_build_with_plan_reads_that_plan_and_keeps_the_root_cache(self) -> None:
        """`proxy build --plan a` lê as fontes do plano escolhido e não grava nada em `plans/a`."""

        with workdir_tempdir() as workdir:
            add_plan(workdir, "a")
            before = tree_state(workdir)

            code, payload = run_cli("proxy", "build", "--workdir", str(workdir), "--plan", "a")

            self.assertEqual(code, 0, payload)
            self.assertEqual({item["source_id"] for item in payload["data"]["proxies"]}, {"main", "broll-01", "music-01"})
            self.assertEqual(changed_paths(before, tree_state(workdir)), set())


if __name__ == "__main__":
    unittest.main()
