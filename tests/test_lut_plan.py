"""Phase 21, passo 4: `.cube` validado, `sources[].input_lut`, `segments[].video.look` e a regra única de cor ativa.

Cobre o critério A7 (tabela de aceite e recusa do `.cube` e do `look`) e o resultado privado da validação:

1. `.cube` válido de `LUT_3D_SIZE` 17, 33 e 65 é aceito como `input_lut` e como `look.path`, também por caminho
   absoluto fora do trabalho.
2. Recusa, sempre `PLAN_INVALID` sem gravar nada e com mensagem que não traz o caminho nem o conteúdo: arquivo
   ausente, relativo que sai da raiz, junction (reparse point), extensão `.3dl` ou ausente, acima de 16 MiB,
   `LUT_3D_SIZE` 1 e 66, N^3 -1 e +1 linhas, valor `abc`, `nan` e `inf`, `LUT_1D_SIZE`, domínio fora do padrão,
   `intensity` -0,01, 1,01, `"1"` e booleano, campo desconhecido em `look`, `input_lut` em fonte de imagem e de áudio.
3. Resultado privado: `_resolved_lut_files` (declarado -> resolvido) e `_color_active`, a regra única que o grafo, a
   aprovação e o cache leem (`color_active`): ativa com `look`, com fonte de `input_lut` usada em segmento ou em camada
   de vídeo, e com fonte em faixa cheia usada; inativa sem nada disso, com `input_lut` em fonte que ninguém usa e com
   imagem JPEG (`yuvj420p`).

Os `.cube` e a fonte em faixa cheia são gerados aqui, numa pasta descartável `tmp-lut-plan-<uuid4>`.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from editor.contracts import CliError
from editor.plan.lut import CubeError, validate_cube_bytes
from editor.plan.schema import CUBE_MAX_BYTES
from editor.plan.validation import color_active, load_validated_plan, validate_plan
from tests.support import remove_tree, require_dependency, require_fixtures, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
IMAGE_FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "phase-1" / "images"


def cube_text(size: int, *, extra_lines: int = 0, header: str | None = None, bad_line: str | None = None) -> str:
    """`.cube` identidade de `size`^3 linhas; `extra_lines` soma (ou subtrai) linhas e `bad_line` troca a última."""

    header = f"LUT_3D_SIZE {size}\n" if header is None else header
    last = max(size - 1, 1)
    rows = [
        f"{r / last:.6f} {g / last:.6f} {b / last:.6f}"
        for b in range(size) for g in range(size) for r in range(size)
    ]
    rows = rows[:extra_lines] if extra_lines < 0 else rows + ["0.5 0.5 0.5"] * extra_lines
    if bad_line is not None:
        rows[-1] = bad_line
    return header + "\n".join(rows) + "\n"


def base_plan() -> dict:
    """Plano do fixture `workflow` reduzido a dois segmentos de vídeo mudos, sem camadas nem áudio extra."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "broll", "kind": "video", "path": "sources/broll.mp4"},
        ],
        "segments": [
            {"video": {"source_id": "main", "in_s": 0, "out_s": 0.5, "fit": "preserve"},
             "audio": {"mode": "mute", "tracks": []}},
            {"video": {"source_id": "broll", "in_s": 0, "out_s": 0.5, "fit": "preserve"},
             "audio": {"mode": "mute", "tracks": []}},
        ],
        "cuts": [],
        "layers": [],
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def tree_state(base: Path) -> dict[str, tuple[int, int]]:
    """Tamanho e `mtime_ns` de cada arquivo do trabalho, para provar que a recusa não gravou nada."""

    return {
        str(path.relative_to(base)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(base.rglob("*")) if path.is_file()
    }


class CubeContentTests(unittest.TestCase):
    """O validador puro do `.cube` (`plan/lut.py`), sem plano nem disco."""

    def refused(self, raw: bytes) -> str:
        with self.assertRaises(CubeError) as raised:
            validate_cube_bytes(raw)
        return str(raised.exception)

    def test_a7_cube_header_variants_are_accepted_and_ignored_fields_do_not_leak(self) -> None:
        """TITLE, comentários, domínio padrão e BOM são aceitos; o tamanho devolvido é o do `LUT_3D_SIZE`."""

        body = cube_text(2, header='# criado fora\nTITLE "x"\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1.0 1 1\nLUT_3D_SIZE 2\n')
        self.assertEqual(validate_cube_bytes(("﻿" + body).encode("utf-8")).size, 2)

    def test_a7_content_cases_are_refused_with_a_fixed_message(self) -> None:
        cases = {
            "LUT_3D_SIZE 1": cube_text(1),
            "LUT_3D_SIZE 66": cube_text(66),
            "N^3 - 1 linhas": cube_text(17, extra_lines=-1),
            "N^3 + 1 linhas": cube_text(17, extra_lines=1),
            "valor abc": cube_text(2, bad_line="abc 0 0"),
            "valor nan": cube_text(2, bad_line="nan 0 0"),
            "valor inf": cube_text(2, bad_line="0 inf 0"),
            "valor 1e999": cube_text(2, bad_line="0 0 1e999"),
            "valor com sublinhado": cube_text(2, bad_line="1_0 0 0"),
            "linha com 2 valores": cube_text(2, bad_line="0 0"),
            "LUT_1D_SIZE": "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n",
            "1D e 3D juntos": "LUT_1D_SIZE 2\n" + cube_text(2),
            "sem LUT_3D_SIZE": "0 0 0\n",
            "domínio fora do padrão": cube_text(2, header="DOMAIN_MAX 2 2 2\nLUT_3D_SIZE 2\n"),
            "campo desconhecido": cube_text(2, header="LUT_3D_INPUT_RANGE 0 1\nLUT_3D_SIZE 2\n"),
            "tamanho repetido": cube_text(2, header="LUT_3D_SIZE 2\nLUT_3D_SIZE 2\n"),
            "cabeçalho depois dos dados": cube_text(2) + "TITLE \"x\"\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                message = self.refused(text.encode("utf-8"))
                self.assertNotIn("abc", message)
        self.assertTrue(self.refused(b"\xff\xfe\x00binario"))


class LutPlanCase(unittest.TestCase):
    """Base: trabalho descartável com as fontes do fixture e utilitários de escrita."""

    @classmethod
    def setUpClass(cls) -> None:
        require_fixtures(WORKFLOW_DIR / "sources")
        cls.base = PROJECT_ROOT / f"tmp-lut-plan-{uuid4().hex}"
        cls.base.mkdir()
        cls.addClassCleanup(remove_tree, cls.base)
        cls.outside = cls.base / "fora"
        cls.outside.mkdir()

    def setUp(self) -> None:
        self.workdir = self.base / f"trabalho-{uuid4().hex}"
        shutil.copytree(WORKFLOW_DIR / "sources", self.workdir / "sources")
        shutil.copy2(WORKFLOW_DIR / "sources" / "main.mp4", self.workdir / "sources" / "broll.mp4")

    def write_plan(self, document: dict) -> None:
        (self.workdir / "plan.json").write_text(json.dumps(document), encoding="utf-8")

    def write_cube(self, name: str, text: str | bytes | None = None, *, size: int = 2) -> str:
        """Grava `name` dentro do trabalho (relativo) com o conteúdo dado, ou uma identidade de `size`."""

        target = self.workdir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            target.write_bytes(text)
        else:
            target.write_text(cube_text(size) if text is None else text, encoding="ascii")
        return name

    def with_input_lut(self, path: str, source_id: str = "main") -> dict:
        document = base_plan()
        next(item for item in document["sources"] if item["id"] == source_id)["input_lut"] = path
        return document

    def with_look(self, look: object) -> dict:
        document = base_plan()
        document["segments"][1]["video"]["look"] = look
        return document

    def assert_refused(self, document: dict, *private: str) -> CliError:
        """`PLAN_INVALID`, nada gravado e nenhum dos textos privados (caminho, conteúdo) na mensagem."""

        self.write_plan(document)
        before = tree_state(self.workdir)
        with self.assertRaises(CliError) as raised:
            validate_plan(self.workdir)
        self.assertEqual(raised.exception.code, "PLAN_INVALID")
        for text in private:
            self.assertNotIn(text, raised.exception.message)
        self.assertEqual(tree_state(self.workdir), before)
        return raised.exception


class CubeFileAcceptanceTests(LutPlanCase):
    """A7, aceite: `.cube` de 17, 33 e 65 como `input_lut` e como `look`."""

    def test_a7_valid_cubes_of_17_33_and_65_are_accepted_as_input_lut_and_look(self) -> None:
        for size in (17, 33, 65):
            with self.subTest(size=size):
                path = self.write_cube(f"luts/id{size}.cube", size=size)
                for document in (self.with_input_lut(path), self.with_look({"path": path, "intensity": 0.5})):
                    self.write_plan(document)
                    result = validate_plan(self.workdir)
                    self.assertEqual(result["segment_count"], 2)

    def test_a7_absolute_cube_outside_the_workdir_is_accepted(self) -> None:
        outside = self.outside / "abs.cube"
        outside.write_text(cube_text(2), encoding="ascii")
        self.write_plan(self.with_input_lut(str(outside)))
        _, validation = load_validated_plan(self.workdir)
        self.assertEqual(validation["_resolved_lut_files"], {str(outside): str(outside)})


class CubeFileRefusalTests(LutPlanCase):
    """A7, recusa: cada caso é `PLAN_INVALID`, sem gravar e sem o caminho nem o conteúdo na mensagem."""

    def refuse_both(self, path: str, *private: str) -> None:
        """O mesmo `.cube` recusado como `input_lut` e como `look.path`."""

        for document in (self.with_input_lut(path), self.with_look({"path": path})):
            self.assert_refused(document, *private)

    def test_a7_missing_file(self) -> None:
        self.refuse_both("luts/ausente-secreto.cube", "ausente-secreto")

    def test_a7_relative_path_that_leaves_the_root(self) -> None:
        (self.outside / "x.cube").write_text(cube_text(2), encoding="ascii")
        self.refuse_both(f"../{self.outside.name}/x.cube", self.outside.name)

    def test_a7_junction_is_refused(self) -> None:
        """Pasta que é junction (reparse point) apontando para um `.cube` válido é recusada."""

        (self.outside / "x.cube").write_text(cube_text(2), encoding="ascii")
        link = self.workdir / "luts-link"
        created = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.outside)],
                                 capture_output=True, check=False)
        require_dependency(created.returncode == 0, "junction de prova (mklink /J)")
        try:
            self.refuse_both("luts-link/x.cube", "luts-link")
        finally:
            os.rmdir(link)

    def test_a7_symlink_to_a_file_is_refused(self) -> None:
        target = self.outside / "y.cube"
        target.write_text(cube_text(2), encoding="ascii")
        link = self.workdir / "atalho.cube"
        try:
            os.symlink(target, link)
        except OSError:
            require_dependency(False, "symlink de prova (permissão de criar links)")
        try:
            self.refuse_both("atalho.cube", "atalho")
        finally:
            link.unlink()

    def test_a7_wrong_or_missing_extension(self) -> None:
        for name in ("luts/id.3dl", "luts/semextensao", "luts/id.cube.txt"):
            with self.subTest(name=name):
                self.write_cube(name)
                self.refuse_both(name, "semextensao")

    def test_a7_file_above_16_mib(self) -> None:
        name = self.write_cube("luts/grande.cube", b"#" * (CUBE_MAX_BYTES + 1))
        self.refuse_both(name, "grande")
        identity = cube_text(2).encode("ascii")
        at_limit = self.write_cube("luts/limite.cube", identity + b"#" * (CUBE_MAX_BYTES - len(identity)))
        self.write_plan(self.with_input_lut(at_limit))
        validate_plan(self.workdir)

    def test_a7_content_cases_through_the_plan(self) -> None:
        cases = {
            "size1": cube_text(1),
            "size66": cube_text(66),
            "menos-uma-linha": cube_text(17, extra_lines=-1),
            "mais-uma-linha": cube_text(17, extra_lines=1),
            "abc": cube_text(2, bad_line="abc 0 0"),
            "nan": cube_text(2, bad_line="nan 0 0"),
            "inf": cube_text(2, bad_line="inf 0 0"),
            "lut1d": "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                path = self.write_cube(f"luts/{name}.cube", text)
                self.refuse_both(path, name, "abc 0 0")

    def test_a7_look_intensity_and_fields(self) -> None:
        path = self.write_cube("luts/ok.cube")
        for intensity in (-0.01, 1.01, "1", True, None):
            with self.subTest(intensity=intensity):
                self.assert_refused(self.with_look({"path": path, "intensity": intensity}))
        for look in ({"path": path, "campo": 1}, {"intensity": 0.5}, {"path": 3}, [path], "luts/ok.cube"):
            with self.subTest(look=look):
                self.assert_refused(self.with_look(look))
        for intensity in (0, 0.5, 1, 1.0):
            with self.subTest(accepted=intensity):
                self.write_plan(self.with_look({"path": path, "intensity": intensity}))
                validate_plan(self.workdir)

    def test_a7_input_lut_only_in_video_sources(self) -> None:
        path = self.write_cube("luts/ok.cube")
        shutil.copy2(IMAGE_FIXTURES / "static.jpg", self.workdir / "sources" / "foto.jpg")
        document = base_plan()
        document["sources"].append({"id": "foto", "kind": "image", "path": "sources/foto.jpg", "input_lut": path})
        self.assert_refused(document)
        document = base_plan()
        document["sources"].append({"id": "trilha", "kind": "audio", "path": "sources/music.mp3", "input_lut": path})
        self.assert_refused(document)


class ColorActiveTests(LutPlanCase):
    """O resultado privado: caminhos resolvidos, `look` na timeline e a regra única de cor ativa."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        super().setUpClass()

    def validation(self, document: dict) -> dict:
        self.write_plan(document)
        return load_validated_plan(self.workdir)[1]

    def add_full_range_source(self) -> None:
        """Fonte H.264 `yuvj420p` (faixa cheia) de 1 s sem áudio, `sources/cheia.mp4`."""

        subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "color=c=gray:s=320x180:r=25:d=1,format=yuvj420p", "-c:v", "libx264", "-pix_fmt", "yuvj420p", "-an",
             str(self.workdir / "sources" / "cheia.mp4")],
            check=True, capture_output=True,
        )

    def test_plan_without_lut_look_or_full_range_has_no_active_color(self) -> None:
        validation = self.validation(base_plan())
        self.assertFalse(color_active(validation))
        self.assertEqual(validation["_resolved_lut_files"], {})
        self.assertNotIn("look", validation["timeline"]["segments"][0])

    def test_look_activates_color_and_reaches_the_timeline_with_the_default_intensity(self) -> None:
        path = self.write_cube("luts/look.cube")
        validation = self.validation(self.with_look({"path": path}))
        self.assertTrue(color_active(validation))
        self.assertEqual(validation["timeline"]["segments"][1]["look"], {"path": path, "intensity": 1.0})
        self.assertEqual(validation["_resolved_lut_files"], {path: str((self.workdir / path).resolve())})

    def test_input_lut_activates_color_only_when_the_source_is_used(self) -> None:
        path = self.write_cube("luts/conv.cube")
        self.assertTrue(color_active(self.validation(self.with_input_lut(path, "main"))))
        document = base_plan()
        document["sources"].append({"id": "sobra", "kind": "video", "path": "sources/main.mp4", "input_lut": path})
        self.assertFalse(color_active(self.validation(document)), "fonte com LUT que ninguém usa não ativa a cor")

    def test_input_lut_of_a_source_used_by_a_video_layer_activates_color(self) -> None:
        path = self.write_cube("luts/conv.cube")
        document = base_plan()
        document["segments"] = document["segments"][:1]
        document["sources"][1]["input_lut"] = path
        document["layers"] = [{
            "type": "video", "start_s": 0, "end_s": 0.4, "x": 0.5, "y": 0.5, "width": 0.4, "height": 0.4,
            "source_id": "broll", "in_s": 0, "out_s": 0.4, "fit": "contain",
        }]
        self.assertTrue(color_active(self.validation(document)))

    def test_full_range_source_activates_color_when_used_and_an_image_never_does(self) -> None:
        self.add_full_range_source()
        document = base_plan()
        document["sources"].append({"id": "cheia", "kind": "video", "path": "sources/cheia.mp4"})
        self.assertFalse(color_active(self.validation(document)), "fonte em faixa cheia que ninguém usa")
        document["segments"].append(
            {"video": {"source_id": "cheia", "in_s": 0, "out_s": 0.5, "fit": "contain"},
             "audio": {"mode": "mute", "tracks": []}})
        validation = self.validation(document)
        self.assertTrue(color_active(validation))
        self.assertEqual(next(item for item in validation["sources"] if item["id"] == "cheia")["color_range"], "pc")
        # JPEG é `yuvj420p` (faixa cheia) e continua no caminho da 2.13.0.
        shutil.copy2(IMAGE_FIXTURES / "static.jpg", self.workdir / "sources" / "foto.jpg")
        with_image = copy.deepcopy(base_plan())
        with_image["sources"].append({"id": "foto", "kind": "image", "path": "sources/foto.jpg"})
        with_image["layers"] = [{
            "type": "image", "start_s": 0, "end_s": 0.4, "x": 0.1, "y": 0.1, "width": 0.3, "height": 0.3,
            "source_id": "foto", "fit": "contain",
        }]
        self.assertFalse(color_active(self.validation(with_image)))


if __name__ == "__main__":
    unittest.main()
