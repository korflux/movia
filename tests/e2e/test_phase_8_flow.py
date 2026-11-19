"""Jornada CLI/HTTP real da revisão; não substitui o checkpoint renderizado no navegador."""
from __future__ import annotations

import json
import unittest
from contextlib import ExitStack

from tests.e2e.test_mvp_flow import assert_json_success, run_cli, workspace_tempdir
from tests.test_decode_windows import plan, segment
from tests.test_live_stream import create_ntsc_source
from tests.test_ui_server import Client, process_alive, wait_until


class ReviewJourneyTests(unittest.TestCase):
    """Exercita versão, janelas adjacentes, revisita e liberação com instância própria."""

    def test_cli_http_review_and_version_invalidation(self):
        with workspace_tempdir("phase-8") as root, ExitStack() as cleanup:
            cleanup.callback(lambda: run_cli("ui", "stop", "--workdir", str(root), "--json"))
            init = run_cli("init", "--workdir", str(root), "--json")
            assert_json_success(self, init, "init")
            (root / "sources").mkdir()
            create_ntsc_source(root / "sources" / "main.mp4")
            document = plan([segment(0, 6), segment(9, 15), segment(18, 24)])
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            started = assert_json_success(self, run_cli("ui", "start", "--no-open", "--workdir", str(root), "--json"), "ui start")["data"]
            client = Client(started["port"])
            self.assertEqual(client.login(started["url"].split("token=", 1)[1]).status, 302)
            state = wait_until(lambda: (lambda item: item if item["state"] == "ready" else None)(
                client.get("/api/state").json["data"]), message="plano não ficou pronto")
            shown = state["plan"]
            origin = {"Origin": f"http://127.0.0.1:{started['port']}"}
            opened = client.request("POST", "/api/review/open", headers=origin, body=json.dumps({
                "plan_sha256": shown["plan_sha256"], "sources_fingerprint": shown["sources_fingerprint"],
                "res": "1/2", "t": "0"}).encode())
            self.assertEqual(opened.status, 200)
            lease = opened.json["data"]["lease"]
            first = client.get(f"/api/review/video?lease={lease}&frame=0")
            self.assertEqual(first.status, 200)
            end = int(first.headers["x-editor-end-frame"])
            second = client.get(f"/api/review/video?lease={lease}&frame={end}")
            self.assertEqual(second.status, 200)
            self.assertEqual(int(second.headers["x-editor-first-frame"]), end)
            third = client.get(f"/api/review/video?lease={lease}&frame={second.headers['x-editor-end-frame']}")
            self.assertEqual(third.status, 200)
            self.assertEqual(third.headers["x-editor-first-frame"], second.headers["x-editor-end-frame"])
            revisited = client.get(f"/api/review/video?lease={lease}&frame=0")
            self.assertEqual(revisited.status, 200)
            self.assertEqual(revisited.headers["x-editor-cache"], "hit")
            self.assertEqual(revisited.body, first.body)
            audio = client.get(f"/api/review/audio?lease={lease}&t=0")
            self.assertEqual(audio.status, 200)
            self.assertGreater(int(audio.headers["x-editor-priming-samples"]), 0)
            self.assertRegex(audio.headers["x-editor-priming-time-base"], r"^\d+/\d+$")
            self.assertIn(b"moof", audio.body)
            # O servidor devolve índices identificáveis; a ordem de apresentação é provada no navegador.
            self.assertNotEqual(first.headers["x-editor-first-frame"], third.headers["x-editor-first-frame"])
            document["layers"] = [{"type": "text", "start_s": 1, "end_s": 2, "x": .1, "y": .1,
                "width": .8, "height": .2, "text": "versão nova", "font": "Arial", "size_px": 20,
                "color": "#FFFFFF", "align": "left", "wrap": True}]
            (root / "plan.json").write_text(json.dumps(document), encoding="utf-8")
            wait_until(lambda: client.get("/api/state").json["data"]["plan"]["plan_sha256"] != shown["plan_sha256"],
                       message="plano alterado não foi carregado")
            self.assertNotEqual(client.get(f"/api/review/video?lease={lease}&frame=0").status, 200)
            closed = client.request("POST", "/api/review/close", headers=origin, body=json.dumps({"lease": lease}).encode())
            self.assertEqual(closed.status, 200)
            assert_json_success(self, run_cli("ui", "stop", "--workdir", str(root), "--json"), "ui stop")
            wait_until(lambda: not process_alive(started["pid"]), message="servidor não encerrou")
