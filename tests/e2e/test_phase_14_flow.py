"""Prova E2E da Phase 14 (A15 a A17): o transporte da revisão fica inteiro, com o painel "Trecho" aberto ou fechado.

Jornada pelos pontos de entrada reais: `init`, `plan validate`, `ui start` num trabalho próprio com `--workdir`
absoluto, a página aberta no Chrome (`tests/e2e/layout_probe.mjs`, CDP) em 800, 1279, 1280 e 1440 px com o painel
aberto e fechado, e `ui stop` do mesmo trabalho sem processo órfão. A expectativa é de tela: o painel sobreposto
(abaixo de 1280 px) não cobre o tempo total, a velocidade nem o volume, e de 1280 px para cima o painel é coluna
própria ao lado do palco. O console da página termina sem erro nem aviso.
"""

from __future__ import annotations

import unittest

from tests.e2e.test_mvp_flow import (
    assert_json_success,
    copy_fixture,
    run_cli,
    workspace_tempdir,
)
from tests.test_ui_layout import TIMECODE, TOLERANCE_PX, probe
from tests.test_ui_server import process_alive, wait_until


CASES = "800:open,800:closed,1279:open,1279:closed,1280:open,1280:closed,1440:open,1440:closed"
OVERLAY_WIDTHS = (800, 1279)
"""Larguras em que o painel aberto é sobreposição ao palco (`@media (max-width: 1279px)`)."""
COLUMN_WIDTHS = (1280, 1440)
"""Larguras em que o painel aberto é coluna própria, como sempre foi."""


class Phase14LayoutFlowTests(unittest.TestCase):
    """O leitor da revisão vê o tempo total e os controles do transporte em toda largura e estado do painel."""

    def stop_interface(self, workdir: object) -> None:
        """Encerra a instância do trabalho se ainda existir (limpeza que roda mesmo se o teste falhar)."""

        run_cli("ui", "stop", "--workdir", str(workdir), "--json")

    def test_transport_stays_whole_from_800_to_1440_px_with_the_panel_open_or_closed(self) -> None:
        with workspace_tempdir("phase-14") as workdir:
            self.addCleanup(self.stop_interface, workdir)
            assert_json_success(self, run_cli("init", "--workdir", str(workdir), "--json"), "init")
            copy_fixture(workdir)
            validation = assert_json_success(
                self, run_cli("plan", "validate", "--workdir", str(workdir), "--json"), "plan validate"
            )["data"]
            self.assertGreater(validation["timeline"]["duration_seconds"], 0)

            started = assert_json_success(
                self, run_cli("ui", "start", "--workdir", str(workdir), "--no-open", "--json"), "ui start"
            )["data"]
            self.assertEqual(started["state"], "started")
            result = probe(started["url"], CASES)

            for measured in result["cases"]:
                requested = measured["requested"]
                with self.subTest(**requested):
                    self.assertEqual(measured["panelAttribute"], requested["panel"])
                    self.assertEqual(measured["unreachable"], [])
                    self.assertTrue(measured["tcTotalReachable"])
                    self.assertRegex(measured["tcTotalText"], TIMECODE)
                    self.assertLessEqual(measured["pageScrollWidth"], requested["width"])
                    if requested["panel"] == "closed":
                        self.assertIsNone(measured["panel"])
                        continue
                    panel, transport = measured["panel"], measured["transport"]
                    if requested["width"] in OVERLAY_WIDTHS:
                        self.assertLessEqual(panel["bottom"], transport["top"] + TOLERANCE_PX)
                    else:
                        self.assertIn(requested["width"], COLUMN_WIDTHS)
                        self.assertLessEqual(transport["right"], panel["left"] + TOLERANCE_PX)
                        self.assertAlmostEqual(panel["bottom"], transport["bottom"], delta=TOLERANCE_PX)
            self.assertEqual(result["console"], [])

            stopped = assert_json_success(
                self, run_cli("ui", "stop", "--workdir", str(workdir), "--json"), "ui stop"
            )["data"]
            self.assertEqual(stopped["state"], "stopped")
            wait_until(lambda: not process_alive(started["pid"]), message="o servidor da interface seguiu vivo após o ui stop")


if __name__ == "__main__":
    unittest.main()
