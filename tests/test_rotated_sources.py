"""Rotação nativa (2.17.0): fonte com rotação de exibição entra com as dimensões exibidas, em todo o produto.

O FFmpeg gira o quadro no decode (autorotate), então a geometria do plano tem de partir da largura e da altura
exibidas. Cobre:

1. `inspect_source` troca largura e altura em 90 e 270 graus, mantém em 0 e 180, e registra a rotação.
2. Vídeo de celular em pé (gravado deitado com matriz de 90 graus) entra num plano 9:16 com `fit: preserve`, sem aviso,
   e a visualização da fonte na revisão sai em pé.
3. A full do plano com a fonte girada é, quadro a quadro, a mesma imagem da full com uma cópia em pé sem metadado
   (`source normalize`), e a preview e o canvas da full 16:9 partem das dimensões exibidas.

As fontes são geradas aqui por `ffmpeg -f lavfi`, numa pasta descartável `tmp-rotated-<uuid4>`.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from uuid import uuid4

from editor import media
from editor.integrity.approval import approve_workdir
from editor.normalize import normalize_source
from editor.plan.validation import validate_plan
from editor.render import live
from editor.render.full import render_full
from tests.support import remove_tree, require_tools

PROJECT_ROOT = Path(__file__).resolve().parents[1]
NO_PROCESSING = {"normalize_loudness": False, "target_lufs": -16, "limiter": {"enabled": False, "ceiling_dbfs": -1},
                 "ducking": False}


def ffmpeg(*arguments: str) -> None:
    """Gera uma mídia de teste; falha do FFmpeg derruba o teste."""

    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *arguments],
                   check=True, capture_output=True)


def plan(path: str, aspect_ratio: str, fit: str) -> dict:
    """Plano de um segmento mudo de 1 s da fonte `cel`."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": aspect_ratio},
        "sources": [{"id": "cel", "kind": "video", "path": path}],
        "segments": [{"video": {"source_id": "cel", "in_s": 0, "out_s": 1, "fit": fit},
                      "audio": {"mode": "mute", "tracks": []}}],
        "cuts": [],
        "layers": [],
        "audio_processing": NO_PROCESSING,
    }


def psnr(first: Path, second: Path) -> float:
    """PSNR médio entre os vídeos de dois MP4 do mesmo tamanho (filtro `psnr` do FFmpeg)."""

    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(first), "-i", str(second), "-lavfi", "psnr", "-f", "null", "-"],
        capture_output=True, encoding="utf-8", errors="replace", check=True,
    )
    line = next(item for item in result.stderr.splitlines() if "PSNR" in item and "average:" in item)
    value = line.split("average:")[1].split()[0]
    return float("inf") if value == "inf" else float(value)


def dimensions(path: Path) -> tuple[int, int]:
    """Largura e altura do primeiro vídeo do arquivo, como o FFprobe as grava."""

    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                             "-of", "csv=p=0", str(path)], capture_output=True, encoding="utf-8", check=True)
    width, height = result.stdout.strip().split(",")
    return int(width), int(height)


class RotatedSourceTests(unittest.TestCase):
    """Fonte girada por metadado, real, pelo FFmpeg local."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.cache = PROJECT_ROOT / f"tmp-rotated-source-{uuid4().hex}"
        cls.cache.mkdir()
        # Gravação deitada 320x180 de um padrão assimétrico, com áudio, a 25 quadros.
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=2", "-c:v", "libx264", "-g", "25",
               "-pix_fmt", "yuv420p", str(cls.cache / "plain.mp4"))
        for angle in (90, 180, 270):
            ffmpeg("-display_rotation", str(angle), "-i", str(cls.cache / "plain.mp4"), "-c", "copy",
                   str(cls.cache / f"rot{angle}.mp4"))

    @classmethod
    def tearDownClass(cls) -> None:
        remove_tree(cls.cache)

    def workdir(self, source: str) -> Path:
        """Trabalho com a fonte dada copiada em `sources/cel.mp4`."""

        root = PROJECT_ROOT / f"tmp-rotated-{uuid4().hex}"
        (root / "sources").mkdir(parents=True)
        (root / "sources" / "cel.mp4").write_bytes((self.cache / source).read_bytes())
        self.addCleanup(remove_tree, root)
        return root

    def test_inspection_reports_displayed_dimensions_and_the_rotation(self) -> None:
        for name, expected in (("plain.mp4", (320, 180, 0)), ("rot90.mp4", (180, 320, 90)),
                               ("rot180.mp4", (320, 180, 180)), ("rot270.mp4", (180, 320, 270))):
            with self.subTest(fonte=name):
                metadata = media.inspect_source(self.cache / name, require_audio=False)
                self.assertEqual((metadata.video_width, metadata.video_height, metadata.rotation), expected)

    def test_portrait_phone_video_is_accepted_with_preserve_in_9_16_and_the_source_view_is_upright(self) -> None:
        root = self.workdir("rot90.mp4")
        (root / "plan.json").write_text(json.dumps(plan("sources/cel.mp4", "9:16", "preserve")), encoding="utf-8")
        result = validate_plan(root)
        record = result["sources"][0]
        self.assertEqual((record["video_width"], record["video_height"], record["rotation"]), (180, 320, 90))
        self.assertNotIn("warnings", result)
        width, height = live.source_canvas(record, "full")
        self.assertLess(width, height)

    def test_full_of_the_rotated_source_is_the_full_of_an_upright_copy(self) -> None:
        for angle, aspect_ratio, fit in ((90, "9:16", "preserve"), (270, "9:16", "crop"), (180, "16:9", "preserve")):
            with self.subTest(rotacao=angle):
                rotated = self.workdir(f"rot{angle}.mp4")
                (rotated / "plan.json").write_text(json.dumps(plan("sources/cel.mp4", aspect_ratio, fit)),
                                                   encoding="utf-8")
                approve_workdir(rotated)
                render_full(rotated, accel="none")

                upright = self.workdir(f"rot{angle}.mp4")
                derived = normalize_source(upright, upright / "sources" / "cel.mp4", "cel")
                self.assertEqual(media.inspect_source(upright / derived["path"], require_audio=False).rotation, 0)
                (upright / "plan.json").write_text(json.dumps(plan(derived["path"], aspect_ratio, fit)),
                                                   encoding="utf-8")
                approve_workdir(upright)
                render_full(upright, accel="none")

                self.assertEqual(dimensions(rotated / "full.mp4"), dimensions(upright / "full.mp4"))
                if aspect_ratio == "16:9":
                    # A largura da full 16:9 vem da primeira fonte, pelas dimensões exibidas.
                    self.assertEqual(dimensions(rotated / "full.mp4")[0], 320)
                # Mesma imagem: a cópia em pé só acrescenta uma geração de compressão (CRF 12).
                self.assertGreater(psnr(rotated / "full.mp4", upright / "full.mp4"), 35.0)


if __name__ == "__main__":
    unittest.main()
