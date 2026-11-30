"""Prova E2E da Phase 21 (A14): a página real avisa "Cor aproximada nesta resolução" na fração com LUT e some no Full.

Jornada pelos pontos de entrada reais: `init`, `ui start` num trabalho próprio com `--workdir` absoluto, a página real
aberta no Chrome (`tests/e2e/color_probe.mjs`, CDP) e `ui stop` do mesmo trabalho (E4: nunca por árvore de processos), sem
processo órfão. A fonte é um quadro cinza uniforme; o plano com LUT usa `input_lut` de inversão. A expectativa é de tela:

- phase-21:A14, plano com LUT: em `1/2` o aviso está visível (com `role="status"`, `aria-live` e o texto), e o pixel central
  do vídeo está invertido (a LUT aparece aplicada na fração); em `full` o aviso está oculto e o pixel continua invertido;
- phase-21:A14, plano sem LUT: o aviso fica oculto em `1/2` e em `full`, e o pixel central é o da fonte.

As capturas (`a14-fracao.png` e `a14-full.png`) ficam numa pasta de evidência temporária cujo caminho a prova imprime; o
console da página termina sem erro nem aviso. Node, FFmpeg ou Chrome ausentes falham o teste nomeando o que falta.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.e2e.test_mvp_flow import PROJECT_ROOT, assert_json_success, run_cli, workspace_tempdir
from tests.support import require_dependency, require_tools
from tests.test_color_render import invert, write_cube
from tests.test_ui_server import process_alive, wait_until

PROBE = PROJECT_ROOT / "tests" / "e2e" / "color_probe.mjs"
CHROME = Path("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
NOTICE = "Cor aproximada nesta resolução; use Full para conferir a LUT."
SOURCE_GRAY = 0x60
"""Cinza uniforme da fonte (RGB 96): invertido vira cerca de 159, bem acima do original no pixel lido pelo canvas."""


def create_source(path: Path) -> None:
    """Fonte H.264 de 2 s, 320x180, cinza uniforme e sem áudio."""

    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"color=c=0x{SOURCE_GRAY:02x}{SOURCE_GRAY:02x}{SOURCE_GRAY:02x}:s=320x180:r=25:d=2,format=yuv420p,"
         "setparams=colorspace=bt709:range=tv", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(path)],
        check=True, capture_output=True,
    )


def plan(with_lut: bool) -> dict[str, object]:
    """Plano de um segmento da fonte, com ou sem `input_lut` de inversão."""

    source = {"id": "main", "kind": "video", "path": "sources/main.mp4"}
    if with_lut:
        source["input_lut"] = "luts/invert.cube"
    return {
        "schema_version": 2, "profile": {"aspect_ratio": "16:9"}, "sources": [source],
        "segments": [{"video": {"source_id": "main", "in_s": 0, "out_s": 1.5, "fit": "preserve"},
                      "audio": {"mode": "mute", "tracks": []}}],
        "cuts": [], "layers": [],
        "audio_processing": {"normalize_loudness": False, "target_lufs": -16,
                             "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False},
    }


class Phase21ColorNoticeFlowTests(unittest.TestCase):
    """O leitor vê o aviso de cor só na fração, com LUT no plano, e a LUT aparece aplicada na imagem."""

    def run_flow(self, with_lut: bool) -> dict[str, object]:
        """Sobe a interface num trabalho próprio, roda a sonda e encerra por `ui stop`; devolve o JSON da sonda."""

        require_tools("node", "ffmpeg", "ffprobe")
        require_dependency(CHROME.is_file(), f"Chrome ({CHROME})")
        with workspace_tempdir("phase-21") as workdir:
            pids: list[int] = []
            try:
                return self.journey(workdir, with_lut, pids)
            finally:
                # Dentro do `with`: o `ui stop` roda antes de a pasta ser apagada, mesmo se a jornada falhar.
                run_cli("ui", "stop", "--workdir", str(workdir), "--json")
                for pid in pids:
                    wait_until(lambda pid=pid: not process_alive(pid), message="o servidor da interface seguiu vivo após o ui stop")

    def journey(self, workdir: Path, with_lut: bool, pids: list[int]) -> dict[str, object]:
        assert_json_success(self, run_cli("init", "--workdir", str(workdir), "--json"), "init")
        (workdir / "sources").mkdir(exist_ok=True)
        create_source(workdir / "sources" / "main.mp4")
        if with_lut:
            (workdir / "luts").mkdir()
            write_cube(workdir / "luts" / "invert.cube", invert)
        (workdir / "plan.json").write_text(json.dumps(plan(with_lut)), encoding="utf-8")
        assert_json_success(self, run_cli("plan", "validate", "--workdir", str(workdir), "--json"), "plan validate")
        started = assert_json_success(
            self, run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json"), "ui start"
        )["data"]
        self.assertEqual(started["state"], "started")
        pids.append(started["pid"])

        evidence = Path(tempfile.mkdtemp(prefix="movia-phase-21-evidence-"))
        result = subprocess.run(
            ["node", str(PROBE), "--url", started["url"], "--shots", str(evidence)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=300,
        )
        probe = json.loads(result.stdout)
        self.assertTrue(probe["ok"], probe.get("error"))
        print(f"\nEvidência da phase 21 (A14, {'com' if with_lut else 'sem'} LUT): {evidence}")
        self.assertTrue((evidence / "a14-fracao.png").is_file())
        self.assertTrue((evidence / "a14-full.png").is_file())
        self.assertEqual(probe["console"], [])

        stopped = assert_json_success(self, run_cli("ui", "stop", "--workdir", str(workdir), "--json"), "ui stop")["data"]
        self.assertEqual(stopped["state"], "stopped")
        wait_until(lambda: not process_alive(started["pid"]), message="o servidor da interface seguiu vivo após o ui stop")
        return probe

    def test_phase_21_a14_the_notice_shows_on_the_fraction_with_a_lut_and_the_lut_is_applied(self) -> None:
        probe = self.run_flow(with_lut=True)
        half, full = probe["half"], probe["full"]
        self.assertEqual((half["resolution"], full["resolution"]), ("1/2", "full"))
        self.assertTrue(half["noticeVisible"])
        self.assertEqual(half["noticeText"], NOTICE)
        self.assertEqual((half["noticeRole"], half["noticeLive"]), ("status", "polite"))
        self.assertFalse(full["noticeVisible"])
        self.assertTrue(full["noticeHidden"])
        for shown in (half, full):
            self.assertGreater(shown["pixel"][1] - SOURCE_GRAY, 30, f"a LUT de inversão não apareceu: {shown['pixel']}")

    def test_phase_21_a14_the_notice_stays_hidden_in_a_plan_without_a_lut(self) -> None:
        probe = self.run_flow(with_lut=False)
        for shown in (probe["half"], probe["full"]):
            self.assertFalse(shown["noticeVisible"])
            self.assertTrue(shown["noticeHidden"])
            self.assertLess(abs(shown["pixel"][1] - SOURCE_GRAY), 12, shown["pixel"])


if __name__ == "__main__":
    unittest.main()
