"""Prova E2E da Phase 15 (A27 e A28) e da UI-04 (2.23.0): a revisão serve o vídeo na hora, avisa durante a medição do ganho,
fica muda até a estimativa, toca com ela enquanto o AAC confirma e segue tocando com o ganho final.

Jornada pelos pontos de entrada reais: `init`, `ui start` num trabalho próprio com `--workdir` absoluto, a página real
aberta no Chrome (`tests/e2e/loudness_probe.mjs`, CDP) e `ui stop` do mesmo trabalho sem processo órfão. O plano
normaliza a sonoridade (alvo -14 LUFS, limiter -1 dBFS) sobre uma fonte sintética de 20 minutos, longa o bastante para a
medição durar mais que o primeiro estado da pré-carga e o aviso aparecer. A expectativa é de tela e de som:

- A27: enquanto o servidor mede e antes da estimativa, o aviso "Medindo sonoridade" está visível (com `role="status"` e
  `aria-live`) e nenhum áudio é decodificado (`webkitAudioDecodedByteCount` em zero); o cursor vai para o ponto clicado e o
  `<video>` mostra o quadro dele sem esperar a medição;
- UI-04: com a estimativa pronta o aviso passa a "Confirmando sonoridade" e o áudio é decodificado com o play ligado, ainda
  durante a medição;
- A28: quando a medição termina o aviso some, o áudio segue decodificado com o play ainda ligado e a mesma página (o
  marcador em `window` sobrevive: nada recarregou).

As capturas (`a27-medindo-sonoridade.png`, `a27-audio-estimado.png` e `a28-audio-liberado.png`) ficam numa pasta de evidência temporária cujo caminho
a prova imprime; o console da página termina sem erro nem aviso.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.e2e.test_mvp_flow import PROJECT_ROOT, assert_json_success, run_cli, workspace_tempdir
from tests.support import require_tools
from tests.test_ui_server import process_alive, wait_until


PROBE = PROJECT_ROOT / "tests" / "e2e" / "loudness_probe.mjs"
SOURCE_SECONDS = 1200
"""Duração da fonte sintética (preto 320x180 a 25 quadros por segundo e um tom): a medição leva dezenas de segundos."""
TARGET_LUFS = -14


def create_long_source(path: Path) -> None:
    """Gera o MP4 H.264/AAC sintético da jornada (vídeo preto e seno de 300 Hz), barato de codificar."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=black:s=320x180:r=25:d={SOURCE_SECONDS}",
            "-f", "lavfi", "-i", f"sine=frequency=300:sample_rate=48000:duration={SOURCE_SECONDS}",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "40", "-g", "50", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest", str(path),
        ],
        capture_output=True, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def normalized_plan() -> dict[str, object]:
    """Plano de um segmento sobre a fonte longa, com normalização a -14 LUFS e limiter a -1 dBFS."""

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": "main", "kind": "video", "path": "sources/long.mp4"}],
        "segments": [
            {
                "video": {"source_id": "main", "in_s": 0, "out_s": SOURCE_SECONDS, "fit": "preserve"},
                "audio": {
                    "mode": "keep",
                    "tracks": [{"source_id": "main", "in_s": 0, "out_s": SOURCE_SECONDS, "gain_db": 0}],
                },
            }
        ],
        "cuts": [],
        "layers": [],
        "audio_processing": {
            "normalize_loudness": True,
            "target_lufs": TARGET_LUFS,
            "limiter": {"enabled": True, "ceiling_dbfs": -1},
            "ducking": False,
        },
    }


class Phase15LoudnessFlowTests(unittest.TestCase):
    """O leitor vê o aviso, não ouve nada até a medição acabar e ouve o áudio da full depois, na mesma página."""

    def stop_interface(self, workdir: object) -> None:
        """Encerra a instância do trabalho se ainda existir (idempotente; roda no `finally`, com a pasta ainda de pé)."""

        run_cli("ui", "stop", "--workdir", str(workdir), "--json")

    def test_a27_a28_the_review_is_muted_until_the_estimate_plays_it_while_measuring_and_never_reloads(self) -> None:
        require_tools("node", "ffmpeg", "ffprobe")
        with workspace_tempdir("phase-15") as workdir:
            started_pids: list[int] = []
            # `try/finally` dentro do `with`: o `ui stop` roda antes de a pasta ser apagada, mesmo se o teste falhar
            # (um `addCleanup` só rodaria depois da remoção, o `ui stop` falharia em silêncio e o servidor ficaria vivo).
            try:
                self.run_journey(workdir, started_pids)
            finally:
                self.stop_interface(workdir)
                for pid in started_pids:
                    wait_until(lambda pid=pid: not process_alive(pid), message="o servidor da interface seguiu vivo após o ui stop")

    def run_journey(self, workdir: Path, started_pids: list[int]) -> None:
        """Corpo da jornada A27/A28; anota em `started_pids` o pid do servidor para o `finally` provar que ele saiu."""

        assert_json_success(self, run_cli("init", "--workdir", str(workdir), "--json"), "init")
        (workdir / "sources").mkdir(exist_ok=True)
        create_long_source(workdir / "sources" / "long.mp4")
        (workdir / "plan.json").write_text(json.dumps(normalized_plan()), encoding="utf-8")
        validation = assert_json_success(
            self, run_cli("plan", "validate", "--workdir", str(workdir), "--json"), "plan validate"
        )["data"]
        self.assertEqual(validation["timeline"]["duration_seconds"], SOURCE_SECONDS)

        started = assert_json_success(
            self, run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json"), "ui start"
        )["data"]
        self.assertEqual(started["state"], "started")
        started_pids.append(started["pid"])

        evidence = Path(tempfile.mkdtemp(prefix="movia-phase-15-evidence-"))
        result = subprocess.run(
            ["node", str(PROBE), "--url", started["url"], "--shots", str(evidence), "--wait-s", "600"],
            cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=900,
        )
        probe = json.loads(result.stdout)
        self.assertTrue(probe["ok"], probe.get("error"))
        print(f"\nEvidência da phase 15 (A27 e A28): {evidence}")

        measuring, estimated, released = probe["measuring"], probe["estimated"], probe["released"]
        # A27: aviso legível e anunciável e nenhum áudio decodificado antes da estimativa; vídeo na hora durante a medição.
        self.assertTrue(measuring["atStart"]["noticeVisible"])
        self.assertIn("Medindo sonoridade", measuring["atStart"]["noticeText"])
        self.assertEqual(measuring["atStart"]["audioDecodedBytes"], 0)
        self.assertEqual(measuring["atStart"]["noticeRole"], "status")
        self.assertEqual(measuring["atStart"]["noticeLive"], "polite")
        self.assertGreater(measuring["movedAt"], 1)
        self.assertGreaterEqual(measuring["whileMeasuring"]["readyState"], 2)
        self.assertGreater(measuring["whileMeasuring"]["videoWidth"], 0)
        self.assertTrue(measuring["whileMeasuring"]["noticeVisible"], "a medição acabou antes de o cursor andar")
        self.assertTrue((evidence / "a27-medindo-sonoridade.png").is_file())
        # UI-04: com a estimativa, o aviso de confirmação segue visível e o áudio já toca, na mesma página.
        self.assertTrue(estimated["noticeVisible"], "a medição acabou antes de o áudio estimado ser observado")
        self.assertIn("Confirmando sonoridade", estimated["noticeText"])
        self.assertGreater(estimated["audioDecodedBytes"], 0)
        self.assertFalse(estimated["paused"])
        self.assertEqual(estimated["marker"], "movia-loudness-probe", "a página foi recarregada")
        self.assertTrue((evidence / "a27-audio-estimado.png").is_file())
        # A28: aviso sumiu, áudio decodificado, play ligado e a mesma página.
        self.assertFalse(released["noticeVisible"])
        self.assertGreater(released["audioDecodedBytes"], 0)
        self.assertFalse(released["paused"])
        self.assertEqual(released["marker"], "movia-loudness-probe", "a página foi recarregada")
        self.assertTrue((evidence / "a28-audio-liberado.png").is_file())
        self.assertEqual(probe["console"], [])

        stopped = assert_json_success(
            self, run_cli("ui", "stop", "--workdir", str(workdir), "--json"), "ui stop"
        )["data"]
        self.assertEqual(stopped["state"], "stopped")
        wait_until(lambda: not process_alive(started["pid"]), message="o servidor da interface seguiu vivo após o ui stop")


if __name__ == "__main__":
    unittest.main()
