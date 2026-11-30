"""Phase 21, passo 6b: a chave do cache da janela da revisão leva a identidade de cada `.cube`.

O grafo da revisão carrega o caminho do `.cube`, não o conteúdo; sem a identidade do arquivo na chave, trocar a LUT
serviria a janela antiga do cache persistente. Cobre o critério A15: com a revisão aberta num plano com `input_lut`,
quando o conteúdo do `.cube` muda a chave da próxima janela muda e o quadro mostrado usa a LUT nova. Cobre também a
preservação: plano sem `.cube` repete a mesma chave e não ganha o campo `luts`.

Cobre também o critério A14 no nível do render (R1 da review): a janela da revisão em `1/2` que lê o proxy de uma fonte
maior que 1280x720 com `input_lut` de inversão sai com o pixel invertido (`ProxyLutReviewTests`). A parte visível (o
aviso na página real) é de `tests/e2e/test_phase_21_flow.py`.

Reusa os patches, os `.cube` e a leitura de quadros de `tests/test_color_render.py`, numa pasta descartável
`tmp-color-render-<uuid4>` própria dessa base.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch
from uuid import uuid4

from editor.plan.validation import load_validated_plan
from editor.render import live
from editor.render.proxy import build_proxies
from tests.support import remove_tree, require_tools
from tests.test_color_render import (
    CENTERS, GRAYS, ColorRenderCase, halve, invert, plan_document, sample, trecho, write_cube,
)


class ReviewLutCacheTests(ColorRenderCase):
    """A15: o conteúdo novo do `.cube` troca a chave e o quadro da próxima janela."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.source("cinza", GRAYS)

    def plan(self, with_lut: bool) -> dict:
        entry = {"id": "cinza", "kind": "video", "path": "sources/cinza.mp4"}
        if with_lut:
            entry["input_lut"] = "luts/conv.cube"
        return plan_document([entry], [trecho("cinza")])

    def key(self, root) -> str:
        document, validation = load_validated_plan(root)
        return live.review_window_key(root, document, validation, 0, 5, "full")

    def test_a15_changed_cube_content_changes_the_window_key_and_the_next_frame(self) -> None:
        root = self.workdir(self.plan(True), "cinza")
        write_cube(root / "luts" / "conv.cube", halve)
        before_key = self.key(root)
        before_frame = self.review_frames(root, 0, 1)[0]

        # Mesmo nome e mesmo tamanho (17^3 linhas): só o conteúdo e o `mtime_ns` mudam.
        cube = root / "luts" / "conv.cube"
        write_cube(cube, invert)
        status = cube.stat()
        os.utime(cube, ns=(status.st_atime_ns, status.st_mtime_ns + 2_000_000_000))

        after_key = self.key(root)
        after_frame = self.review_frames(root, 0, 1)[0]
        self.assertNotEqual(after_key, before_key, "a janela antiga seria servida do cache")
        gray = CENTERS[1]
        self.assertGreater(sample(after_frame, gray)[0], sample(before_frame, gray)[0] + 30)

    def test_plan_without_cube_keeps_a_stable_key_and_ignores_unreferenced_cube_files(self) -> None:
        root = self.workdir(self.plan(False), "cinza")
        key = self.key(root)
        self.assertEqual(self.key(root), key)
        self.assertEqual(load_validated_plan(root)[1]["_resolved_lut_files"], {})
        with patch.object(live, "_file_identity", wraps=live._file_identity) as identity:
            self.key(root)
        identified = [call.args[0] for call in identity.call_args_list]
        self.assertFalse([path for path in identified if str(path).endswith(".cube")])


class ProxyLutReviewTests(unittest.TestCase):
    """A14 (render): a LUT aparece aplicada na revisão em fração que lê o proxy."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")
        cls.base = Path(__file__).resolve().parents[1] / f"tmp-review-lut-proxy-{uuid4().hex}"
        cls.base.mkdir()
        cls.addClassCleanup(remove_tree, cls.base)

    def test_a14_half_resolution_reading_the_proxy_shows_the_inverted_pixel(self) -> None:
        """Fonte 1920x1080 cinza com `input_lut` de inversão: no proxy lido em `1/2` o pixel central sai invertido."""

        root = self.base / "trabalho"
        (root / "sources").mkdir(parents=True)
        (root / "luts").mkdir()
        write_cube(root / "luts" / "invert.cube", invert)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "color=c=0x606060:s=1920x1080:r=25:d=1,format=yuv420p,setparams=colorspace=bt709:range=tv", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", "-an", str(root / "sources" / "cinza.mp4")], check=True, capture_output=True)
        plan = {
            "schema_version": 2, "profile": {"aspect_ratio": "16:9"},
            "sources": [{"id": "cinza", "kind": "video", "path": "sources/cinza.mp4", "input_lut": "luts/invert.cube"}],
            "segments": [{"video": {"source_id": "cinza", "in_s": 0, "out_s": 0.8, "fit": "preserve"},
                          "audio": {"mode": "mute", "tracks": []}}],
            "cuts": [], "layers": [],
            "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                                 "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
        }
        (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        self.assertEqual(build_proxies(root)["proxies"][0]["status"], "created")
        document, validation = load_validated_plan(root)

        def center(read_paths: dict) -> int:
            state = live.prepare_review_video(root, document, validation, 5, 1, "1/2", read_paths=read_paths)
            script = root / "filter.txt"
            script.write_text(state.graph.filter_complex, encoding="utf-8")
            out = ["-map", f"[{state.graph.video_label}]", "-frames:v", "1", "-an", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]
            raw = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
                                  *live.live_arguments(state, script, out)], capture_output=True, check=True).stdout
            return raw[(state.height // 2) * state.width + state.width // 2]

        source_y = 0x60 * 219 // 255 + 16  # cinza 0x60 em faixa de TV, cerca de 100
        expected = 251 - source_y
        proxy_y = center({"cinza": root / "proxy" / "cinza.mp4"})
        self.assertLessEqual(abs(proxy_y - expected), 6, f"proxy: {proxy_y}, esperado perto de {expected}")
        self.assertGreater(proxy_y - source_y, 30, "a LUT de inversão não apareceu")


if __name__ == "__main__":
    unittest.main()
