"""Prova do layout responsivo da interface de revisão (phase 14, A15 a A17): o painel "Trecho" e a barra de transporte;
e, num plano 9:16, o palco numa coluna à direita com o painel e a timeline à esquerda (P9 de `docs/design/adicoes.md`).

Renderiza a página real no Chrome (`tests/e2e/layout_probe.mjs`, CDP sem dependência nova) contra um servidor
que o `ui start` sobe num trabalho descartável com `--workdir` absoluto e que o `ui stop` do mesmo trabalho
encerra. Cada caso mede o que o humano vê: se o painel cobre o transporte, se o tempo total cabe na janela e se
o conjunto de controles continua alcançável (`elementFromPoint`), com o console sem erro nem aviso.

Os dois módulos de teste da phase (este e `tests/e2e/test_phase_14_flow.py`) compartilham `layout_session` e
`probe`; os valores esperados de A17 (de 1280 px para cima nada muda) são o layout anterior à correção: painel
em coluna própria de 320 px, na altura do transporte.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Iterator
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.support import remove_tree, require_tools


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_ROOT / "tests" / "fixtures" / "workflow"
PROBE = PROJECT_ROOT / "tests" / "e2e" / "layout_probe.mjs"
PANEL_WIDTH_PX = 320
"""Largura do painel "Trecho" aberto (`.shell` em `app.css`)."""
TIMECODE = r"^\d{2}:\d{2}:\d{2}:\d{2}$"
TOLERANCE_PX = 1.0
"""Folga de arredondamento do layout em frações de pixel."""


def run_cli(*arguments: str) -> dict[str, Any]:
    """Executa `python -m editor ... --json` e devolve o envelope; falha o teste se o comando não for `ok`."""

    result = subprocess.run(
        [sys.executable, "-B", "-m", "editor", *arguments, "--json"],
        cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    payload = json.loads(result.stdout)
    if not payload["ok"]:
        raise AssertionError(f"{arguments[0]} {arguments[1]} falhou: {payload['error']['code']}")
    return payload


@contextmanager
def layout_session(aspect_ratio: str = "16:9") -> Iterator[str]:
    """Sobe a interface num trabalho copiado do fixture e devolve a URL com o token; encerra por `ui stop` ao sair.

    Com `aspect_ratio` diferente do 16:9 do fixture, o plano copiado troca a proporção e põe `fit: crop` nos segmentos,
    porque fonte horizontal num canvas de outra proporção exige `contain` ou `crop`.
    """

    workdir = PROJECT_ROOT / f"tmp-ui-layout-{uuid4().hex}"
    workdir.mkdir()
    try:
        plan = json.loads((WORKFLOW_DIR / "plan.json").read_text(encoding="utf-8"))
        if aspect_ratio != "16:9":
            plan["profile"]["aspect_ratio"] = aspect_ratio
            for segment in plan["segments"]:
                segment["video"]["fit"] = "crop"
        (workdir / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
        shutil.copytree(WORKFLOW_DIR / "sources", workdir / "sources")
        started = run_cli("ui", "start", "--workdir", str(workdir), "--no-open")
        try:
            yield started["data"]["url"]
        finally:
            subprocess.run(
                [sys.executable, "-B", "-m", "editor", "ui", "stop", "--workdir", str(workdir), "--json"],
                cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
    finally:
        remove_tree(workdir)


def probe(url: str, cases: str, height: int = 720) -> dict[str, Any]:
    """Roda a sonda de layout (`--cases 800:open,...`, janela de `height` px) numa única sessão do navegador e devolve o JSON dela."""

    require_tools("node")
    result = subprocess.run(
        ["node", str(PROBE), "--url", url, "--cases", cases, "--height", str(height)],
        cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    payload = json.loads(result.stdout)
    if not payload["ok"]:
        raise AssertionError(f"sonda de layout falhou: {payload['error']}")
    return payload


class ResponsiveLayoutTests(unittest.TestCase):
    """O painel sobreposto (abaixo de 1280 px) não cobre o transporte; de 1280 px para cima o layout é o de sempre."""

    @classmethod
    def setUpClass(cls) -> None:
        """Mede os sete casos de uma vez (uma sessão só: o servidor aceita 2 sessões de navegador por instância)."""

        with layout_session() as url:
            cls.result = probe(url, "800:open,800:closed,1279:open,1279:closed,1279:open,1440:open,1440:closed")
        cls.cases = cls.result["cases"]

    def case(self, index: int, width: int, panel: str) -> dict[str, Any]:
        """O caso medido na posição `index`, conferindo que é o pedido."""

        measured = self.cases[index]
        self.assertEqual(measured["requested"], {"width": width, "panel": panel})
        self.assertEqual(measured["panelAttribute"], panel)
        return measured

    def assert_transport_free(self, measured: dict[str, Any]) -> None:
        """Todo controle do transporte, o tempo total inclusive, está inteiro na janela e sem nada por cima."""

        self.assertEqual(measured["unreachable"], [], measured["requested"])
        self.assertTrue(measured["tcTotalReachable"], measured["requested"])
        self.assertRegex(measured["tcTotalText"], TIMECODE)
        total = measured["controls"]["tc-total"]["rect"]
        self.assertLessEqual(total["right"], measured["viewport"]["width"] + TOLERANCE_PX)
        self.assertLessEqual(total["right"], measured["transport"]["right"] + TOLERANCE_PX)
        self.assertLessEqual(measured["pageScrollWidth"], measured["viewport"]["width"])

    def test_a15_panel_open_at_800_px_leaves_the_transport_and_the_total_time_visible(self) -> None:
        """A15: 800 px com "Trecho" aberto; o painel termina onde o transporte começa e o tempo total aparece inteiro."""

        measured = self.case(0, 800, "open")
        self.assertIsNotNone(measured["panel"])
        self.assertLessEqual(measured["panel"]["bottom"], measured["transport"]["top"] + TOLERANCE_PX)
        self.assert_transport_free(measured)

    def test_a16_at_1279_px_the_transport_is_whole_with_the_panel_open_and_closed(self) -> None:
        """A16: 1279 px, painel aberto, fechado e aberto de novo; o transporte inteiro nos três e o painel abre e fecha."""

        opened = self.case(2, 1279, "open")
        closed = self.case(3, 1279, "closed")
        reopened = self.case(4, 1279, "open")
        self.assertIsNotNone(opened["panel"])
        self.assertIsNone(closed["panel"])
        self.assertIsNotNone(reopened["panel"])
        self.assertLessEqual(opened["panel"]["bottom"], opened["transport"]["top"] + TOLERANCE_PX)
        for measured in (opened, closed, reopened):
            self.assert_transport_free(measured)
        # Fechado, o transporte volta a ocupar a largura toda.
        self.assertAlmostEqual(closed["transport"]["width"], 1279, delta=TOLERANCE_PX)

    def test_a17_from_1280_px_up_nothing_changes(self) -> None:
        """A17: 1440 px, painel aberto e fechado; o painel é coluna própria de 320 px na altura do transporte."""

        opened = self.case(5, 1440, "open")
        closed = self.case(6, 1440, "closed")
        for measured in (opened, closed):
            self.assert_transport_free(measured)
        panel = opened["panel"]
        self.assertAlmostEqual(panel["width"], PANEL_WIDTH_PX, delta=TOLERANCE_PX)
        self.assertAlmostEqual(panel["right"], 1440, delta=TOLERANCE_PX)
        self.assertAlmostEqual(panel["bottom"], opened["transport"]["bottom"], delta=TOLERANCE_PX)
        self.assertAlmostEqual(opened["transport"]["width"], 1440 - PANEL_WIDTH_PX, delta=TOLERANCE_PX)
        self.assertIsNone(closed["panel"])
        self.assertAlmostEqual(closed["transport"]["width"], 1440, delta=TOLERANCE_PX)

    def test_every_case_leaves_the_console_without_errors_or_warnings(self) -> None:
        """Checagem de console da regressão: as telas de A15 a A17 abrem sem erro nem aviso novo."""

        self.assertEqual(self.result["console"], [])


PORTRAIT_HEIGHT_PX = 900
"""Altura da janela nos casos 9:16 (a janela de referência do catálogo de design, 1440 x 900)."""
PORTRAIT_STAGE_MIN_PX = 500
"""Largura mínima do palco à direita no 9:16 (`--portrait-stage-w` em `app.css`), a que cabe o transporte em duas linhas."""
TOPBAR_PX = 52
FOOT_PX = 28


class PortraitLayoutTests(unittest.TestCase):
    """Plano 9:16 na Montagem: a partir de 1280 px o palco é uma coluna à direita da altura toda; abaixo, a grade de sempre."""

    @classmethod
    def setUpClass(cls) -> None:
        """Mede os três casos numa sessão só, num trabalho cujo plano é 9:16."""

        with layout_session("9:16") as url:
            cls.result = probe(url, "1440:open,1440:closed,1279:closed", height=PORTRAIT_HEIGHT_PX)
        cls.cases = cls.result["cases"]

    def assert_stage_column(self, measured: dict[str, Any]) -> None:
        """Palco colado à direita, da barra superior ao rodapé, na largura mínima, com o transporte inteiro."""

        stage = measured["stage"]
        self.assertEqual(measured["aspect"], "9:16")
        self.assertAlmostEqual(stage["right"], 1440, delta=TOLERANCE_PX)
        self.assertAlmostEqual(stage["width"], PORTRAIT_STAGE_MIN_PX, delta=TOLERANCE_PX)
        self.assertAlmostEqual(stage["top"], TOPBAR_PX, delta=TOLERANCE_PX)
        self.assertAlmostEqual(stage["bottom"], PORTRAIT_HEIGHT_PX - FOOT_PX, delta=TOLERANCE_PX)
        self.assertEqual(measured["unreachable"], [], measured["requested"])
        self.assertTrue(measured["tcTotalReachable"])
        self.assertLessEqual(measured["pageScrollWidth"], measured["viewport"]["width"])
        timeline = measured["timeline"]
        self.assertAlmostEqual(timeline["left"], 0, delta=TOLERANCE_PX)
        self.assertAlmostEqual(timeline["right"], stage["left"], delta=TOLERANCE_PX)

    def test_panel_open_sits_above_the_timeline_on_the_left(self) -> None:
        """1440 px, painel aberto: o painel ocupa a coluna esquerda acima da timeline, sem invadir o palco."""

        measured = self.cases[0]
        self.assertEqual(measured["requested"], {"width": 1440, "panel": "open"})
        self.assert_stage_column(measured)
        panel = measured["panel"]
        self.assertAlmostEqual(panel["left"], 0, delta=TOLERANCE_PX)
        self.assertAlmostEqual(panel["right"], measured["stage"]["left"], delta=TOLERANCE_PX)
        self.assertAlmostEqual(panel["top"], TOPBAR_PX, delta=TOLERANCE_PX)
        self.assertAlmostEqual(panel["bottom"], measured["timeline"]["top"], delta=TOLERANCE_PX)

    def test_panel_closed_gives_the_left_column_to_the_timeline(self) -> None:
        """1440 px, painel fechado: a timeline sobe e ocupa a coluna esquerda inteira."""

        measured = self.cases[1]
        self.assertEqual(measured["requested"], {"width": 1440, "panel": "closed"})
        self.assertIsNone(measured["panel"])
        self.assert_stage_column(measured)
        self.assertAlmostEqual(measured["timeline"]["top"], TOPBAR_PX, delta=TOLERANCE_PX)
        self.assertAlmostEqual(measured["timeline"]["bottom"], PORTRAIT_HEIGHT_PX - FOOT_PX, delta=TOLERANCE_PX)

    def test_below_1280_px_the_usual_grid_stays(self) -> None:
        """1279 px: a grade é a de sempre (palco na largura toda, timeline embaixo), porque o painel sobreposto depende dela."""

        measured = self.cases[2]
        self.assertEqual(measured["aspect"], "9:16")
        self.assertAlmostEqual(measured["stage"]["width"], 1279, delta=TOLERANCE_PX)
        self.assertAlmostEqual(measured["timeline"]["top"], measured["stage"]["bottom"], delta=TOLERANCE_PX)
        self.assertEqual(measured["unreachable"], [])

    def test_console_without_errors_or_warnings(self) -> None:
        """O plano 9:16 abre sem erro nem aviso no console."""

        self.assertEqual(self.result["console"], [])


FULLSCREEN_PROBE = PROJECT_ROOT / "tests" / "e2e" / "fullscreen_probe.mjs"


def fullscreen_probe(url: str) -> dict[str, Any]:
    """Roda a sonda da tela cheia (1440 x 900) e devolve o JSON dela."""

    require_tools("node")
    result = subprocess.run(
        ["node", str(FULLSCREEN_PROBE), "--url", url],
        cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    payload = json.loads(result.stdout)
    if not payload["ok"]:
        raise AssertionError(f"sonda da tela cheia falhou: {payload['error']}")
    return payload


class FullscreenTests(unittest.TestCase):
    """P8: o botão do transporte põe o palco em tela cheia com as faixas, a barra move o cursor e F sai.

    O Chrome headless recusa a tela cheia real; a sonda a simula com o CSS e o JavaScript do produto (ver o cabeçalho de
    `fullscreen_probe.mjs`). O sumiço das faixas com o mouse parado só vale reproduzindo e fica fora (sem H.264 no headless).
    """

    @classmethod
    def setUpClass(cls) -> None:
        with layout_session() as url:
            cls.landscape = fullscreen_probe(url)
        with layout_session("9:16") as url:
            cls.portrait = fullscreen_probe(url)

    def test_entering_fills_the_screen_with_the_bands_and_the_transport_at_the_bottom(self) -> None:
        """O palco cobre a janela, o botão vira "Sair", as faixas trazem trabalho, proporção, selo e o aviso de saída."""

        entered = self.landscape["entered"]
        self.assertEqual(entered["fullscreen"], "stage")
        self.assertEqual(entered["buttonLabel"], "Sair da tela cheia (F)")
        self.assertEqual(entered["icon"], "#i-fullscreen-exit")
        self.assertEqual(entered["topDisplay"], "flex")
        self.assertRegex(entered["title"], r" / Raiz$")
        self.assertRegex(entered["meta"], r"^16:9 · \d+×\d+$")
        self.assertEqual(entered["seal"], "Rascunho")
        self.assertEqual(entered["hint"], "Tela cheia · Esc ou F para sair")
        self.assertGreater(entered["cuts"], 0)
        stage = entered["stage"]
        self.assertEqual((stage["left"], stage["top"], stage["width"], stage["height"]), (0, 0, 1440, 900))
        self.assertAlmostEqual(entered["transport"]["bottom"], 900, delta=TOLERANCE_PX)
        self.assertLess(entered["bar"]["bottom"], entered["transportStart"]["top"])

    def test_bar_click_moves_the_cursor_and_the_selection_shows_on_the_bar(self) -> None:
        """Clique no meio da barra leva o cursor ao meio da montagem (2 s); I e O desenham o trecho sobre ela."""

        self.assertEqual(self.landscape["afterBarClick"]["current"], "00:00:01:00")
        selection = self.landscape["selection"]["selection"]
        self.assertIsNotNone(selection)
        self.assertEqual(selection["left"], "50%")

    def test_f_leaves_and_hides_the_bands(self) -> None:
        """F sai da tela cheia: o botão volta a "Tela cheia" e a faixa do topo some."""

        exited = self.landscape["exited"]
        self.assertIsNone(exited["fullscreen"])
        self.assertEqual(exited["buttonLabel"], "Tela cheia (F)")
        self.assertEqual(exited["topDisplay"], "none")
        self.assertLess(exited["stage"]["width"], 1440)

    def test_portrait_plan_keeps_the_transport_in_one_row(self) -> None:
        """No 9:16 o transporte da coluna estreita tem duas linhas; na tela cheia volta a uma, com o timecode ao lado do play."""

        entered = self.portrait["entered"]
        self.assertEqual(entered["fullscreen"], "stage")
        self.assertRegex(entered["meta"], r"^9:16 · ")
        self.assertAlmostEqual(entered["transport"]["width"], 1440, delta=TOLERANCE_PX)
        play, timecode = entered["transportStart"], entered["timecode"]
        self.assertLess(abs((play["top"] + play["bottom"]) / 2 - (timecode["top"] + timecode["bottom"]) / 2), 4)

    def test_console_without_errors_or_warnings(self) -> None:
        """Entrar, usar e sair da tela cheia não deixa erro nem aviso no console."""

        self.assertEqual(self.landscape["console"], [])
        self.assertEqual(self.portrait["console"], [])


class ProbeDependencyTests(unittest.TestCase):
    """A sonda sem Node falha o teste nomeando `node`, em vez de `FileNotFoundError` sem contexto."""

    def test_probe_without_node_fails_naming_it(self) -> None:
        """Com `node` simulado como ausente, `probe` falha antes de lançar o subprocesso e a mensagem nomeia `node`."""

        with patch("editor.dependencies.resolve_executable", return_value=None):
            with patch("subprocess.run") as launched:
                with self.assertRaises(AssertionError) as raised:
                    probe("http://127.0.0.1:1/", "800:open")
        self.assertIn("node", str(raised.exception))
        launched.assert_not_called()


if __name__ == "__main__":
    unittest.main()
