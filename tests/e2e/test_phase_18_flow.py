"""Prova E2E da Phase 18 (A12 a A15, A17, A18 e A19): trilhas e crossfade na timeline e no painel "Trecho" da revisão.

Jornada pelos pontos de entrada reais: `init`, `ui start` num trabalho temporário com `--workdir` absoluto, a página real aberta
no Chrome (`tests/e2e/timeline_probe.mjs`, CDP) e `ui stop` do mesmo trabalho, sem encerramento por árvore de processos (E4).
O trabalho tem três planos (PLAN-02): a raiz, com trilhas dos três papéis (duas de música sobrepostas, uma com fades e
pontos de ganho) e um corte J com `crossfade`, `plans/sem-trilhas`, o mesmo corte sem crossfade e sem `audio_tracks`, e `plans/voz-e-musica`, só com trilhas de voz e de música (a faixa "Efeitos" não aparece, A12).

A prova automática afirma o que o DOM mostra (dicas, painel, console sem erro nem aviso); o que só a imagem mostra (A12 a A15 e A18)
fica nas capturas `root.png`, `sem-trilhas.png`, `voz-e-musica.png` e `a17-painel-trilhas.png` (o painel depois do Alt+clique), numa pasta de evidência temporária cujo caminho a prova imprime, para o
verificador conferir. A18 (timeline e painel iguais aos da 2.9.0) compara `sem-trilhas.png` com a captura da mesma sonda feita
sobre o código de `7fadb93`, que o líder prepara.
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


PROBE = PROJECT_ROOT / "tests" / "e2e" / "timeline_probe.mjs"
SOURCE_SECONDS = 8
CUT_SECONDS = 0.5


def run_ffmpeg(arguments: list[str]) -> None:
    """Executa o FFmpeg local; falha com o `stderr` quando o código de saída não é zero."""

    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments], capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def create_sources(folder: Path) -> None:
    """Gera as duas fontes de vídeo (ruído de sementes diferentes) e as três de áudio (senos) do cenário."""

    for name, seed in (("a.mp4", 1), ("b.mp4", 2)):
        run_ffmpeg(
            [
                "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=25:duration={SOURCE_SECONDS}",
                "-f", "lavfi", "-i", f"anoisesrc=r=48000:a=0.3:c=white:seed={seed}:d={SOURCE_SECONDS}",
                "-t", str(SOURCE_SECONDS), "-ac", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(folder / name),
            ]
        )
    for name, frequency, seconds in (("voz.wav", 300, 6), ("musica.wav", 440, 12), ("efeito.wav", 880, 6)):
        run_ffmpeg(["-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration={seconds}", "-ac", "2", str(folder / name)])


def base_plan(crossfade: bool) -> dict[str, object]:
    """Dois segmentos de 4 s (fontes `a` e `b`) com um corte J de 0,5 s e, se pedido, `crossfade` nele."""

    def segment(source_id: str, out_s: float) -> dict[str, object]:
        return {
            "video": {"source_id": source_id, "in_s": 0, "out_s": 4, "fit": "preserve"},
            "audio": {"mode": "keep", "tracks": [{"source_id": source_id, "in_s": 0, "out_s": out_s, "gain_db": 0}]},
        }

    cut: dict[str, object] = {"after_segment": 1, "type": "j", "duration_s": CUT_SECONDS}
    if crossfade:
        cut["crossfade"] = True
    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "a", "kind": "video", "path": "sources/a.mp4"},
            {"id": "b", "kind": "video", "path": "sources/b.mp4"},
            {"id": "voz", "kind": "audio", "path": "sources/voz.wav"},
            {"id": "musica", "kind": "audio", "path": "sources/musica.wav"},
            {"id": "efeito", "kind": "audio", "path": "sources/efeito.wav"},
        ],
        "segments": [segment("a", 4), segment("b", 4 + CUT_SECONDS)],
        "cuts": [cut],
        "layers": [],
    }


def tracks_plan() -> dict[str, object]:
    """Plano da raiz: o corte com crossfade e trilhas dos três papéis, duas delas de música sobrepostas (A13)."""

    document = base_plan(True)
    document["audio_tracks"] = [
        {"source_id": "voz", "role": "voice", "start_s": 1, "end_s": 5, "fade_in_s": 0.5},
        {"source_id": "musica", "role": "music", "start_s": 0, "end_s": 7, "gain_db": -3, "fade_in_s": 1, "fade_out_s": 1.5,
         "gain_points": [{"t_s": 1, "gain_db": 0}, {"t_s": 4, "gain_db": -9}]},
        {"source_id": "musica", "role": "music", "start_s": 3, "end_s": 8, "in_s": 2},
        {"source_id": "efeito", "role": "effect", "start_s": 5, "end_s": 7, "fade_out_s": 0.5},
    ]
    return document


def voice_and_music_plan() -> dict[str, object]:
    """Plano só com trilhas de voz e de música, sem efeito: a imagem dele prova que a faixa "Efeitos" não aparece (A12)."""

    document = base_plan(False)
    document["audio_tracks"] = [
        {"source_id": "voz", "role": "voice", "start_s": 1, "end_s": 5},
        {"source_id": "musica", "role": "music", "start_s": 0, "end_s": 7},
    ]
    return document


class Phase18TimelineFlowTests(unittest.TestCase):
    """O revisor vê as faixas de trilha e o crossfade, lê as dicas e o painel, e o console termina limpo."""

    def stop_interface(self, workdir: object) -> None:
        """Encerra a instância do trabalho se ainda existir (idempotente; roda no `finally`, com a pasta ainda de pé)."""

        run_cli("ui", "stop", "--workdir", str(workdir), "--json")

    def test_a12_a13_a14_a15_a17_a18_a19_timeline_and_panel_show_tracks_and_crossfade(self) -> None:
        """A12, A13, A14, A15, A17, A18, A19: capturas dos três planos (o de voz e música prova a ausência da faixa "Efeitos"), dicas, Alt+clique, painel e console sem erro."""

        require_tools("node", "ffmpeg", "ffprobe")
        with workspace_tempdir("phase-18") as workdir:
            started_pids: list[int] = []
            # `try/finally` dentro do `with`: o `ui stop` roda antes de a pasta ser apagada, mesmo se o teste falhar.
            try:
                self.run_journey(workdir, started_pids)
            finally:
                self.stop_interface(workdir)
                for pid in started_pids:
                    wait_until(lambda pid=pid: not process_alive(pid), message="o servidor da interface seguiu vivo após o ui stop")

    def run_journey(self, workdir: Path, started_pids: list[int]) -> None:
        """Corpo da jornada; anota em `started_pids` o pid do servidor para o `finally` provar que ele saiu."""

        assert_json_success(self, run_cli("init", "--workdir", str(workdir), "--json"), "init")
        (workdir / "sources").mkdir(exist_ok=True)
        create_sources(workdir / "sources")
        (workdir / "plan.json").write_text(json.dumps(tracks_plan()), encoding="utf-8")
        (workdir / "plans" / "sem-trilhas").mkdir(parents=True)
        (workdir / "plans" / "sem-trilhas" / "plan.json").write_text(json.dumps(base_plan(False)), encoding="utf-8")
        (workdir / "plans" / "voz-e-musica").mkdir(parents=True)
        (workdir / "plans" / "voz-e-musica" / "plan.json").write_text(json.dumps(voice_and_music_plan()), encoding="utf-8")
        assert_json_success(self, run_cli("plan", "validate", "--workdir", str(workdir), "--json"), "plan validate")
        for name in ("sem-trilhas", "voz-e-musica"):
            assert_json_success(
                self, run_cli("plan", "validate", "--workdir", str(workdir), "--plan", name, "--json"), "plan validate"
            )

        started = assert_json_success(
            self, run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json"), "ui start"
        )["data"]
        self.assertEqual(started["state"], "started")
        started_pids.append(started["pid"])

        evidence = Path(tempfile.mkdtemp(prefix="movia-phase-18-evidence-"))
        result = subprocess.run(
            ["node", str(PROBE), "--url", started["url"], "--plans", "root,sem-trilhas,voz-e-musica", "--journey", "root", "--shots", str(evidence)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=300,
        )
        probe = json.loads(result.stdout)
        self.assertTrue(probe["ok"], probe.get("error"))
        print(f"\nEvidência da phase 18 (A12 a A15, A17, A18 e A19): {evidence}")

        for name in ("root.png", "sem-trilhas.png", "voz-e-musica.png", "a17-painel-trilhas.png"):
            self.assertTrue((evidence / name).is_file(), name)
        journey = probe["journey"]
        # A14: a dica de cada papel traz o papel, os intervalos e o ganho em dB sob o ponteiro.
        self.assertIn("Trilha 1 (Voz)", journey["tips"]["voice"])
        self.assertIn("Trilha 2 (Música)", journey["tips"]["music"])
        self.assertIn("Trilha 4 (Efeitos)", journey["tips"]["effect"])
        for tip in journey["tips"].values():
            self.assertRegex(tip, r"Montagem \d+\.\d{3} s a \d+\.\d{3} s")
            self.assertRegex(tip, r"Ganho: -?\d+\.\d dB")
        # A15: o bloco de áudio do segmento que entra explica o crossfade na dica.
        self.assertIn("Crossfade", journey["crossfadeTip"])
        # A16/A17: o Alt+clique na trilha de música leva o painel a listar "Trilhas" depois de "Segmentos", com o papel.
        headings = journey["panel"]["headings"]
        self.assertEqual(headings[:2], ["Segmentos", "Trilhas"])
        self.assertIn("Música", journey["panel"]["text"])
        self.assertIn("musica", journey["panel"]["text"])
        # A19: o console do navegador não registrou erro nem aviso em toda a jornada.
        self.assertEqual(probe["console"], [])

        stopped = assert_json_success(
            self, run_cli("ui", "stop", "--workdir", str(workdir), "--json"), "ui stop"
        )["data"]
        self.assertEqual(stopped["state"], "stopped")
        wait_until(lambda: not process_alive(started["pid"]), message="o servidor da interface seguiu vivo após o ui stop")


if __name__ == "__main__":
    unittest.main()
