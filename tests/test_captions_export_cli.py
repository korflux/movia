"""Testes da phase 20 (passo 6): `editor render captions --format srt|vtt` (A12, A14, A16 a A23 da spec).

Cada teste monta um trabalho descartável com uma fonte real de áudio e vídeo (gerada uma vez por `ffmpeg`), um plano
com legendas, aprova pela CLI e exporta pela CLI real (subprocesso `python -m editor`), então o envelope, o código de
saída e os bytes em disco são os que um agente veria. Só A20 (falha da publicação) chama a função da CLI em processo, para
poder falhar o `os.replace` sem depender do sistema de arquivos.

Plano base: segmentos de 0 a 2 s e de 4 a 6 s da fonte; três legendas, das quais a do meio (2,2 a 3,0 s da fonte) cai no
trecho cortado e fica `unplaced`. Tempos esperados na timeline: item 1 em 0,2 a 1,2 s e item 3 em 2,5 a 3,5 s.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any
import unittest
from unittest.mock import patch

from editor import dependencies
from editor.cli import export_captions
from editor.contracts import CliError
from tests.support import make_directory_link, remove_directory_link, require_dependency, require_tools
from tests.test_captions_plan import caption, segment
from tests.test_preview_render import run_module, workspace_tempdir

SRT_EXPECTED = (
    "1\n00:00:00,200 --> 00:00:01,200\nTom & <Jerry>\nsegunda\n\n"
    "2\n00:00:02,500 --> 00:00:03,500\nFim\n\n"
)
VTT_EXPECTED = (
    "WEBVTT\n\n00:00:00.200 --> 00:00:01.200\nTom &amp; &lt;Jerry&gt;\nsegunda\n\n"
    "00:00:02.500 --> 00:00:03.500\nFim\n\n"
)


class CaptionsExportCliTests(unittest.TestCase):
    """A12 a A23: exportação de legendas pela CLI real, com barreira de aprovação e publicação atômica."""

    @classmethod
    def setUpClass(cls) -> None:
        """Gera a fonte única de 10 s com áudio e abre o espaço descartável dos trabalhos."""

        require_tools("ffmpeg", "ffprobe")
        cls.workspace = workspace_tempdir()
        cls.root = cls.workspace.__enter__()
        cls.addClassCleanup(cls.workspace.__exit__, None, None, None)
        cls.source = cls.root / "main.mp4"
        ffmpeg = dependencies.resolve_executable("ffmpeg")
        subprocess.run(
            [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=2:d=10",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10", "-c:v", "libx264",
             "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(cls.source)],
            capture_output=True, check=True,
        )
        cls.counter = 0

    def plan(self, **overrides: Any) -> dict[str, Any]:
        """Plano base com as três legendas; `overrides` troca campos de topo (por exemplo, `captions`)."""

        document = {
            "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
            "sources": [{"id": "main", "kind": "video", "path": str(self.source)}],
            "segments": [segment(0, 2), segment(4, 6)], "cuts": [], "layers": [],
            "captions": {
                "style": {"font": "Arial", "size_px": 32, "color": "#FFFFFF"},
                "items": [
                    caption(0.2, 1.2, text="Tom & <Jerry>\r\nsegunda"),
                    caption(2.2, 3.0, text="CORTADO"),
                    caption(4.5, 5.5, text="Fim"),
                ],
            },
        }
        document.update(overrides)
        return document

    def workdir(self, document: dict[str, Any] | None = None, *, name: str | None = None) -> Path:
        """Cria um trabalho novo com o plano na raiz (ou em `plans/<name>/`) e devolve a raiz."""

        type(self).counter += 1
        workdir = self.root / f"w{self.counter}"
        directory = workdir / "plans" / name if name else workdir
        directory.mkdir(parents=True)
        (directory / "plan.json").write_text(json.dumps(document or self.plan()), encoding="utf-8")
        return workdir

    def cli(self, *arguments: str) -> tuple[int, dict[str, Any]]:
        """Roda `python -m editor <argumentos> --json` e devolve o código de saída e o envelope JSON do stdout."""

        result = run_module(*arguments, "--json")
        return result.returncode, json.loads(result.stdout)

    def approve(self, workdir: Path, plan_name: str | None = None) -> None:
        """Aprova o plano pela CLI (e exige o sucesso, porque a aprovação é pré-condição dos testes)."""

        extra = ["--plan", plan_name] if plan_name else []
        code, payload = self.cli("approve", "--workdir", str(workdir), *extra)
        self.assertEqual(code, 0, payload)

    def snapshot(self, workdir: Path) -> dict[str, str]:
        """Caminho relativo e SHA-256 de cada arquivo do trabalho (o `.tmp` vazio não conta), para provar o que mudou."""

        return {
            path.relative_to(workdir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(workdir.rglob("*")) if path.is_file()
        }

    def export(self, workdir: Path, fmt: str, *extra: str) -> tuple[int, dict[str, Any]]:
        """`editor render captions --format <fmt>` no trabalho."""

        return self.cli("render", "captions", "--workdir", str(workdir), "--format", fmt, *extra)

    def test_a12_srt_export_returns_the_envelope_and_writes_the_table_file(self) -> None:
        """A12: sucesso com caminho relativo, formato `srt`, 2 cues e avisos; `captions.srt` segue a tabela (smoke por subprocesso)."""

        workdir = self.workdir()
        self.approve(workdir)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["command"], "render captions")
        data = payload["data"]
        self.assertEqual(data["relative_artifact_path"], "captions.srt")
        self.assertEqual(Path(data["artifact_path"]), workdir / "captions.srt")
        self.assertEqual((data["format"], data["cue_count"]), ("srt", 2))
        self.assertIn("warnings", data)
        self.assertEqual((workdir / "captions.srt").read_bytes(), SRT_EXPECTED.encode("utf-8"))
        self.assertEqual(list((workdir / ".tmp").iterdir()), [])

    def test_a12_vtt_export_writes_the_vtt_table_file(self) -> None:
        """A12: o mesmo plano em `vtt` publica `captions.vtt` com `WEBVTT`, ponto nos ms e o escape de `&`, `<` e `>`."""

        workdir = self.workdir()
        self.approve(workdir)

        code, payload = self.export(workdir, "vtt")

        self.assertEqual(code, 0, payload)
        self.assertEqual((payload["data"]["format"], payload["data"]["cue_count"]), ("vtt", 2))
        self.assertEqual((workdir / "captions.vtt").read_bytes(), VTT_EXPECTED.encode("utf-8"))
        self.assertFalse((workdir / "captions.srt").exists())

    def test_a14_unplaced_item_stays_out_of_the_file_and_is_listed_in_the_warnings(self) -> None:
        """A14: o item 2 (`unplaced`) não vira cue e seu número aparece nos avisos do envelope."""

        workdir = self.workdir()
        self.approve(workdir)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 0, payload)
        self.assertNotIn("CORTADO", (workdir / "captions.srt").read_text(encoding="utf-8"))
        self.assertEqual(payload["data"]["warnings"], [{"code": "CAPTIONS_UNPLACED", "items": [2]}])

    def test_without_unplaced_items_the_warnings_are_empty(self) -> None:
        """Sem item `unplaced` a lista de avisos é vazia (campo sempre presente)."""

        document = self.plan()
        document["captions"]["items"] = [caption(0.2, 1.2, text="Só um")]
        workdir = self.workdir(document)
        self.approve(workdir)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["data"]["warnings"], [])

    def test_a16_named_plan_writes_in_its_own_folder_and_the_root_gets_no_file(self) -> None:
        """A16: com `--plan a` o arquivo fica em `plans/a/` e a raiz não ganha arquivo de legenda."""

        workdir = self.workdir(name="a")
        self.approve(workdir, "a")

        code, payload = self.export(workdir, "srt", "--plan", "a")

        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["data"]["relative_artifact_path"], "plans/a/captions.srt")
        self.assertEqual((workdir / "plans" / "a" / "captions.srt").read_bytes(), SRT_EXPECTED.encode("utf-8"))
        self.assertEqual([path.name for path in workdir.glob("captions.*")], [])

    def test_a17_without_approval_is_refused_and_nothing_is_written(self) -> None:
        """A17: sem `approval.json` a exportação falha com `APPROVAL_REQUIRED` (exit 5) e nenhum arquivo de legenda existe."""

        workdir = self.workdir()
        before = self.snapshot(workdir)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 5, payload)
        self.assertEqual(payload["error"]["code"], "APPROVAL_REQUIRED")
        self.assertEqual(self.snapshot(workdir), before)
        self.assertEqual([path.name for path in workdir.glob("captions.*")], [])

    def test_a18_changed_plan_is_stale_and_keeps_the_existing_caption_file(self) -> None:
        """A18: aprovado e depois alterado dá `APPROVAL_STALE` e o `captions.srt` que já existia fica intacto."""

        workdir = self.workdir()
        self.approve(workdir)
        (workdir / "captions.srt").write_bytes(b"ANTIGO\n")
        changed = self.plan()
        changed["captions"]["items"][2]["text"] = "Mudou depois da aprovação"
        (workdir / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
        before = self.snapshot(workdir)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 5, payload)
        self.assertEqual(payload["error"]["code"], "APPROVAL_STALE")
        self.assertEqual(self.snapshot(workdir), before)
        self.assertEqual((workdir / "captions.srt").read_bytes(), b"ANTIGO\n")

    def test_a19_plan_without_captions_or_with_everything_unplaced_is_captions_required(self) -> None:
        """A19: aprovado sem `captions`, ou com todos os itens `unplaced`, dá `CAPTIONS_REQUIRED` (exit 5) sem gravar nada."""

        without = self.plan()
        del without["captions"]
        all_unplaced = self.plan()
        all_unplaced["captions"]["items"] = [caption(2.2, 3.0, text="CORTADO")]
        for name, document in (("sem captions", without), ("todos unplaced", all_unplaced)):
            with self.subTest(caso=name):
                workdir = self.workdir(document)
                self.approve(workdir)
                before = self.snapshot(workdir)

                code, payload = self.export(workdir, "srt")

                self.assertEqual(code, 5, payload)
                self.assertEqual(payload["error"]["code"], "CAPTIONS_REQUIRED")
                self.assertEqual(self.snapshot(workdir), before)
                self.assertEqual([path.name for path in workdir.glob("captions.*")], [])

    def test_a20_existing_file_is_replaced_whole(self) -> None:
        """A20: um `captions.srt` anterior é substituído por inteiro (nenhum byte do antigo sobra) e `.tmp` fica vazio."""

        workdir = self.workdir()
        self.approve(workdir)
        (workdir / "captions.srt").write_bytes(b"ANTIGO " * 4_000)

        code, payload = self.export(workdir, "srt")

        self.assertEqual(code, 0, payload)
        self.assertEqual((workdir / "captions.srt").read_bytes(), SRT_EXPECTED.encode("utf-8"))
        self.assertEqual(list((workdir / ".tmp").iterdir()), [])

    def test_a20_failed_publication_keeps_the_previous_file_and_leaves_no_temporary(self) -> None:
        """A20: se o `os.replace` da publicação falha, o arquivo anterior fica intacto e nenhum temporário sobra."""

        workdir = self.workdir()
        self.approve(workdir)
        (workdir / "captions.srt").write_bytes(b"ANTIGO\n")
        listing = sorted(path.name for path in workdir.iterdir())

        with patch("editor.workdir.os.replace", side_effect=OSError("falha injetada")):
            with self.assertRaises(CliError) as raised:
                export_captions(workdir, "srt")

        self.assertEqual(raised.exception.code, "OUTPUT_PUBLISH_FAILED")
        self.assertEqual((workdir / "captions.srt").read_bytes(), b"ANTIGO\n")
        self.assertEqual(sorted(path.name for path in workdir.iterdir()), listing)
        self.assertEqual(list((workdir / ".tmp").iterdir()), [])

    def test_a21_directory_or_link_at_the_destination_is_output_invalid_and_nothing_is_written_through(self) -> None:
        """A21: `captions.srt` que é diretório ou link (junção) dá `OUTPUT_INVALID` e nada é escrito por ele."""

        directory_case = self.workdir()
        self.approve(directory_case)
        (directory_case / "captions.srt").mkdir()
        before = self.snapshot(directory_case)
        code, payload = self.export(directory_case, "srt")
        self.assertEqual(code, 5, payload)
        self.assertEqual(payload["error"]["code"], "OUTPUT_INVALID")
        self.assertEqual(self.snapshot(directory_case), before)
        self.assertEqual(list((directory_case / "captions.srt").iterdir()), [])

        link_case = self.workdir()
        self.approve(link_case)
        elsewhere = self.root / f"elsewhere-{self.counter}"
        elsewhere.mkdir()
        link = link_case / "captions.srt"
        created = make_directory_link(link, elsewhere, check=False)
        require_dependency(created.returncode == 0, "link de diretório de prova (junction ou symlink)")
        try:
            code, payload = self.export(link_case, "srt")
            self.assertEqual(code, 5, payload)
            self.assertEqual(payload["error"]["code"], "OUTPUT_INVALID")
            self.assertEqual(list(elsewhere.iterdir()), [])
            self.assertTrue(os.path.lexists(link))
        finally:
            remove_directory_link(link)  # remove só a junção, nunca o alvo

    def test_a22_missing_or_unknown_format_is_argument_invalid_and_writes_nothing(self) -> None:
        """A22: `--format` ausente, desconhecido ou em outra caixa dá `ARGUMENT_INVALID` (exit 2) sem gravar."""

        workdir = self.workdir()
        self.approve(workdir)
        before = self.snapshot(workdir)

        cases = (
            ("render", "captions", "--workdir", str(workdir)),
            ("render", "captions", "--workdir", str(workdir), "--format", "ass"),
            ("render", "captions", "--workdir", str(workdir), "--format", "SRT"),
            ("render", "captions", "--workdir", str(workdir), "--format", ""),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments[3:]):
                code, payload = self.cli(*arguments)
                self.assertEqual(code, 2, payload)
                self.assertEqual(payload["error"]["code"], "ARGUMENT_INVALID")
                self.assertEqual(self.snapshot(workdir), before)

    def test_a23_export_leaves_approval_plan_preview_and_full_byte_for_byte(self) -> None:
        """A23: exportar não toca em `approval.json`, `plan.json`, `preview.mp4` nem `full.mp4` (só cria a legenda)."""

        workdir = self.workdir()
        self.approve(workdir)
        (workdir / "preview.mp4").write_bytes(b"preview-de-prova")
        (workdir / "full.mp4").write_bytes(b"full-de-prova")
        before = self.snapshot(workdir)

        code, payload = self.export(workdir, "vtt")

        self.assertEqual(code, 0, payload)
        after = self.snapshot(workdir)
        self.assertEqual({key: value for key, value in after.items() if key != "captions.vtt"}, before)
        self.assertIn("captions.vtt", after)


if __name__ == "__main__":
    unittest.main()
