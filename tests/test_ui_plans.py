"""Testes da seleção de plano na interface de revisão (phase 12): o plano da página, nunca o da raiz por engano.

A infraestrutura (trabalho descartável, servidor em thread, cliente com cookie, planos e fontes sintéticos) é a de
`tests/test_ui_server.py`; aqui ficam só os testes de plano:
- passo 1: o ponto único que resolve o plano (`UiServer.plan_context`), `GET /api/state` com a lista de planos e o estado de
  cada um (A2, A11), a borda do nome do plano na query e no corpo, validado antes do disco (A9) e a `Origin` obrigatória
  nos POST com plano (A10);
- passo 2: mídia, seleção e modo Fonte pelo plano da query, o vínculo de revisão preso ao plano da página (a versão que ele
  confere, o cache e a pré-carga seguem os planos exibidos) e plano inválido sem revisão (A1, A3, A11, A14);
- passo 3: vagas de stream, fonte e quadro por plano exibido: duas páginas do mesmo navegador em planos diferentes tocam e
  revisam juntas sem se derrubar, e o teto de três FFmpeg por sessão vale para a soma delas (A4);
- passo 4: a aprovação pela interface grava só no plano da página, amarrada à versão exibida, com `SOURCE_ID_CONFLICT` antes
  de gravar, o selo de cada plano e plano inválido sem aprovação (A5, A6, A7, A8, A11; no lugar do A10 da phase-11).

Todos os testes usam HTTP, plano, fontes e FFprobe reais (sem FFmpeg de streaming nos testes do estado).
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from editor.plan.validation import validate_plan
from editor.ui import playback as ui_playback
from editor.ui import review as ui_review
from editor.ui import server as ui_server
from editor.workdir import resolve_plan
from tests.test_decode_windows import plan as base_plan, segment, track
from tests.test_plan_layout import make_junction
from tests.test_ui_server import (
    BigSourceTestCase, Client, Harness, Response, UiTestCase, open_slow_stream, serving, simple_plan, ui_workdir, wait_until,
)


def short_plan() -> dict[str, Any]:
    """Plano de um segmento de 2 s sobre `main`, distinto do `simple_plan` (7 s) em hash e duração."""

    return base_plan([segment(1, 3)])


class PlanUiTestCase(UiTestCase):
    """Trabalho descartável com o plano da raiz (`simple_plan`) e auxiliares para criar planos extras e ler o estado."""

    def setUp(self) -> None:
        self.workdir_context = ui_workdir()
        self.workdir = self.workdir_context.__enter__()
        self.addCleanup(self.workdir_context.__exit__, None, None, None)
        self.install(self.workdir, simple_plan(), names=("main.mp4", "logo.png", "voice.wav"))

    def add_plan(self, name: str, document: dict[str, Any] | str) -> Path:
        """Grava `plans/<nome>/plan.json` (JSON do documento, ou o texto dado, para plano ilegível) e devolve a pasta."""

        directory = self.workdir / "plans" / name
        directory.mkdir(parents=True, exist_ok=True)
        text = document if isinstance(document, str) else json.dumps(document)
        (directory / "plan.json").write_text(text, encoding="utf-8")
        return directory

    def state(self, client: Client, query: str = "") -> Response:
        """`GET /api/state` com a query dada (por exemplo `?plan=a`)."""

        return client.get(f"/api/state{query}")

    def settled(self, client: Client) -> dict[str, Any]:
        """`data` de `GET /api/state` quando nenhum plano da lista está mais em `loading` (a vigia de cada um é assíncrona)."""

        def ready() -> dict[str, Any] | None:
            response = self.state(client)
            self.assertEqual(response.status, 200, response.body)
            data = response.json["data"]
            return data if all(item["state"] != "loading" for item in data["plans"]) else None

        return wait_until(ready, timeout_s=30, message="algum plano continuou carregando")

    def by_name(self, data: dict[str, Any]) -> dict[str | None, dict[str, Any]]:
        """As linhas do seletor indexadas pelo nome (`None` é a raiz)."""

        return {item["name"]: item for item in data["plans"]}

    def post(self, harness: Harness, client: Client, path: str, body: Any, *, origin: bool = True) -> Response:
        """POST JSON com a origem própria (ou sem `Origin`)."""

        headers = {"Origin": f"http://127.0.0.1:{harness.port}"} if origin else {}
        return client.request("POST", path, body=json.dumps(body).encode(), headers=headers)

    def approve_body(self, **extra: Any) -> dict[str, Any]:
        """Corpo de `POST /api/approve` com valores no formato aceito (hash e impressão de 64 hexadecimais)."""

        return {"plan_sha256": "a" * 64, "sources_fingerprint": "b" * 64, **extra}

    def open_body(self, **extra: Any) -> dict[str, Any]:
        """Corpo de `POST /api/review/open` com valores no formato aceito."""

        return {"plan_sha256": "a" * 64, "sources_fingerprint": "b" * 64, "res": "full", "t": "0", **extra}

    def shown(self, client: Client, plan: str | None = None) -> dict[str, str]:
        """Os dois valores que a página devolve ao abrir a revisão ou aprovar: hash e impressão do plano exibido."""

        shown = self.state(client, "" if plan is None else f"?plan={plan}").json["data"]["plan"]
        return {"plan_sha256": shown["plan_sha256"], "sources_fingerprint": shown["sources_fingerprint"]}

    def open_review(self, harness: Harness, client: Client, plan: str | None = None, *, resolution: str = "1/4",
                    **overrides: Any) -> Response:
        """`POST /api/review/open` como a página: a versão exibida do plano (`None` é a raiz, sem o campo `plan`)."""

        body = {**self.shown(client, plan), "res": resolution, "t": "0", **overrides}
        if plan is not None:
            body["plan"] = plan
        return self.post(harness, client, "/api/review/open", body)


class PlanListTests(PlanUiTestCase):
    """A2 e A11: a lista de planos com o estado de cada um, e o estado de um plano pedido pelo nome."""

    def test_without_a_plans_folder_the_230_fields_stay_and_only_the_root_is_listed(self) -> None:
        with serving(self.workdir) as harness:
            data = self.state(harness.client()).json["data"]
        for field in ("workdir_name", "preferences_id", "state", "error", "resolutions", "plan", "approval"):
            self.assertIn(field, data)
        self.assertEqual(data["state"], "ready")
        self.assertIsNone(data["plan_name"])
        # 2.22.0 (S5): cada plano diz também a proporção e a situação da aprovação.
        self.assertEqual(data["plans"], [{"name": None, "state": "ready", "error": None, "aspect_ratio": "16:9", "approval": "none"}])
        self.assertIsNone(data["plans_error"])
        self.assertEqual(data["approval"], {"state": "none", "approved_at": None})
        self.assertFalse((self.workdir / "plans").exists())

    def test_the_state_lists_the_root_and_every_plan_with_its_own_state_even_an_invalid_one(self) -> None:
        self.add_plan("a", short_plan())
        self.add_plan("b", "{ isto não é JSON")
        with serving(self.workdir) as harness:
            client = harness.client()
            data = self.settled(client)
            self.assertEqual([item["name"] for item in data["plans"]], [None, "a", "b"])
            listed = self.by_name(data)
            self.assertEqual((listed[None]["state"], listed["a"]["state"], listed["b"]["state"]), ("ready", "ready", "invalid"))
            self.assertIsNone(listed["a"]["error"])
            self.assertEqual(listed["b"]["error"]["code"], "PLAN_INVALID")
            raw = self.state(client).body.decode("utf-8")
        # O estado de cada linha é seguro: nada de caminho, do nome do trabalho nem de pasta de plano.
        for secret in (str(self.workdir), "plans\\", "plans/"):
            self.assertNotIn(secret, raw)

    def test_each_listed_plan_carries_its_aspect_ratio_and_approval_situation(self) -> None:
        """S5 (2.22.0): o seletor mostra a proporção e a situação de cada plano; a aprovação da raiz não vaza para os outros."""
        self.add_plan("a", short_plan())
        self.add_plan("b", "{ isto não é JSON")
        with serving(self.workdir) as harness:
            client = harness.client()
            plan = self.settled(client)["plan"]
            approved = client.request("POST", "/api/approve", body=json.dumps(
                {"plan_sha256": plan["plan_sha256"], "sources_fingerprint": plan["sources_fingerprint"]}).encode(),
                headers={"Origin": f"http://127.0.0.1:{harness.port}"})
            self.assertEqual(approved.status, 200, approved.body)
            listed = self.by_name(self.state(client).json["data"])
        self.assertEqual((listed[None]["aspect_ratio"], listed[None]["approval"]), ("16:9", "current"))
        self.assertEqual((listed["a"]["aspect_ratio"], listed["a"]["approval"]), ("16:9", "none"))
        self.assertEqual((listed["b"]["aspect_ratio"], listed["b"]["approval"]), (None, "none"))

    def test_asking_for_a_plan_returns_that_plan_and_never_the_root(self) -> None:
        self.add_plan("a", short_plan())
        root_hash = validate_plan(self.workdir)["plan_sha256"]
        extra_hash = validate_plan(resolve_plan(self.workdir, "a"))["plan_sha256"]
        self.assertNotEqual(root_hash, extra_hash)
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root = self.state(client).json["data"]
            extra = self.state(client, "?plan=a").json["data"]
        self.assertEqual((root["plan_name"], root["plan"]["plan_sha256"], root["plan"]["duration_s"]), (None, root_hash, 7.0))
        self.assertEqual((extra["plan_name"], extra["plan"]["plan_sha256"], extra["plan"]["duration_s"]), ("a", extra_hash, 2.0))
        self.assertEqual(extra["state"], "ready")
        # A situação da aprovação é a do plano pedido: `a` não tem `approval.json` (nunca a da raiz no lugar dela).
        self.assertEqual(extra["approval"], {"state": "none", "approved_at": None})
        self.assertEqual([item["name"] for item in extra["plans"]], [None, "a"])

    def test_an_unreadable_plan_is_marked_invalid_and_has_no_plan_to_review(self) -> None:
        """A11: o plano quebrado aparece no seletor como inválido, com erro seguro e sem visão; o resto segue."""

        self.add_plan("a", short_plan())
        self.add_plan("quebrado", "{ isto não é JSON")
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            broken = self.state(client, "?plan=quebrado")
            good = self.state(client, "?plan=a")
        self.assertEqual(broken.status, 200, broken.body)
        data = broken.json["data"]
        self.assertEqual((data["state"], data["plan"], data["plan_name"]), ("invalid", None, "quebrado"))
        self.assertEqual(data["error"]["code"], "PLAN_INVALID")
        self.assertEqual(good.json["data"]["state"], "ready")

    def test_a_root_without_plan_json_does_not_block_the_other_plans(self) -> None:
        (self.workdir / "plan.json").unlink()
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            data = self.settled(client)
            extra = self.state(client, "?plan=a").json["data"]
        self.assertEqual((self.by_name(data)[None]["state"], self.by_name(data)["a"]["state"]), ("missing", "ready"))
        self.assertEqual(extra["plan"]["duration_s"], 2.0)

    def test_editing_one_plan_revalidates_only_that_plan(self) -> None:
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root_before = self.state(client).json["data"]["plan"]["plan_sha256"]
            extra_before = self.state(client, "?plan=a").json["data"]["plan"]["plan_sha256"]
            self.add_plan("a", base_plan([segment(1, 4)]))
            wait_until(
                lambda: self.state(client, "?plan=a").json["data"]["plan"]["plan_sha256"] != extra_before,
                timeout_s=15, message="o hash do plano extra não mudou",
            )
            self.assertEqual(self.state(client).json["data"]["plan"]["plan_sha256"], root_before)

    def test_a_plan_removed_from_plans_leaves_the_list_and_loses_its_context(self) -> None:
        directory = self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            self.assertIn("a", harness.server._contexts)
            (directory / "plan.json").unlink()
            data = self.state(client).json["data"]
            self.assertEqual([item["name"] for item in data["plans"]], [None])
            self.assertNotIn("a", harness.server._contexts)
            gone = self.state(client, "?plan=a")
            self.assertEqual((gone.status, gone.code), (404, "PLAN_NOT_FOUND"))

    def test_closing_the_server_stops_the_watch_of_every_plan(self) -> None:
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            self.settled(harness.client())
            watched = [context.plan_state for context in harness.server._contexts.values()]
            self.assertEqual(len(watched), 1)
        wait_until(lambda: all(not state._thread.is_alive() for state in watched), timeout_s=10,
                   message="a vigia do plano extra continuou viva")

    def test_an_unsafe_plans_folder_is_a_safe_refusal_and_the_root_keeps_being_served(self) -> None:
        """Com `plans/` linkado a raiz segue (A1) e a lista traz só ela, com a recusa segura; pedir um plano é `WORKDIR_INVALID`."""

        elsewhere = self.workdir / "elsewhere" / "plans"
        (elsewhere / "a").mkdir(parents=True)
        (elsewhere / "a" / "plan.json").write_text(json.dumps(short_plan()), encoding="utf-8")
        make_junction(self.workdir / "plans", elsewhere)
        with serving(self.workdir) as harness:
            client = harness.client()
            data = self.state(client).json["data"]
            refused = self.state(client, "?plan=a")
        self.assertEqual((data["state"], data["plan"]["duration_s"]), ("ready", 7.0))
        # 2.22.0 (S5): cada plano diz também a proporção e a situação da aprovação.
        self.assertEqual(data["plans"], [{"name": None, "state": "ready", "error": None, "aspect_ratio": "16:9", "approval": "none"}])
        self.assertEqual(data["plans_error"]["code"], "WORKDIR_INVALID")
        self.assertEqual((refused.status, refused.code), (409, "WORKDIR_INVALID"))
        for secret in (str(self.workdir), "elsewhere"):
            self.assertNotIn(secret, json.dumps(data) + refused.body.decode("utf-8"))


HOSTILE_NAMES = (
    "..", ".", "../a", "a/b", "a\\b", "A", "con", "com1", "nul", "a b", "-a", "a.json", "%2e%2e", "a%00", "a%2fb", "á", "a;b",
)
"""Nomes que `validate_plan_name` recusa (travessia, separador, maiúscula, reservado do Windows, caractere fora do padrão)."""


class PlanNameBoundaryTests(PlanUiTestCase):
    """A9 e A10: o nome do plano vindo do navegador é validado antes do disco, na query e no corpo, e o POST exige `Origin`."""

    def assert_refused(self, response: Response, status: int, code: str) -> None:
        """Recusa com status e código esperados e mensagem sem caminho, sem o nome recebido e sem o nome do trabalho."""

        self.assertEqual((response.status, response.code), (status, code), response.body)
        text = response.body.decode("utf-8")
        for secret in (str(self.workdir), self.workdir.name, "plan.json", "plans/", "plans\\", "\\\\"):
            self.assertNotIn(secret, text)

    def assert_nothing_written(self) -> None:
        """Nenhum `approval.json` (da raiz nem de plano) e nenhuma pasta de plano nova."""

        self.assertFalse((self.workdir / "approval.json").exists())
        self.assertEqual(sorted(path.name for path in (self.workdir / "plans").iterdir()), ["a"])
        self.assertEqual(sorted(path.name for path in (self.workdir / "plans" / "a").iterdir()), ["plan.json"])

    def test_a_hostile_name_in_the_query_is_refused_before_any_disk_access_or_process(self) -> None:
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            contexts = dict(harness.server._contexts)
            with patch.object(ui_server, "list_plan_names", side_effect=AssertionError("tocou o disco")) as listing, \
                    patch.object(ui_playback, "spawn_ffmpeg", side_effect=AssertionError("abriu processo")):
                for name in HOSTILE_NAMES:
                    with self.subTest(name=name):
                        self.assert_refused(self.state(client, f"?plan={quote(name, safe='')}"), 400, "PLAN_NAME_INVALID")
                listing.assert_not_called()
            self.assertEqual(harness.server._contexts, contexts)
        self.assertEqual(sorted(path.name for path in (self.workdir / "plans").iterdir()), ["a"])

    def test_the_query_format_is_closed_for_empty_long_repeated_and_unknown_fields(self) -> None:
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            for query in ("?plan=", "?plan=a&plan=a", "?plano=a", "?plan=a&x=1", "?x=1"):
                with self.subTest(query=query):
                    self.assert_refused(self.state(client, query), 400, "ARGUMENT_INVALID")
            # Nome grande demais é nome inválido (A9), mesmo acima do limite de 64, e antes de tocar o disco.
            for size in (65, 100, 1500):
                with self.subTest(size=size):
                    self.assert_refused(self.state(client, f"?plan={'a' * size}"), 400, "PLAN_NAME_INVALID")
            self.assertEqual(self.state(client, f"?plan={'a' * 64}").code, "PLAN_NOT_FOUND")
            # Só o `plan` ganha esse código; os demais campos seguem ARGUMENT_INVALID.
            self.assert_refused(client.get(f"/api/selection?start=0&end=1&plan=a&x={'a' * 40}"), 400, "ARGUMENT_INVALID")
            self.assert_refused(client.get(f"/api/frame?t={'1' * 40}&res=full"), 400, "ARGUMENT_INVALID")

    def test_a_valid_name_outside_the_listing_is_not_found(self) -> None:
        self.add_plan("a", short_plan())
        (self.workdir / "plans" / "sem-plano").mkdir()
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            contexts = dict(harness.server._contexts)
            for name in ("zz", "sem-plano", "a2"):
                with self.subTest(name=name):
                    self.assert_refused(self.state(client, f"?plan={name}"), 404, "PLAN_NOT_FOUND")
            self.assertEqual(harness.server._contexts, contexts)
        self.assertFalse((self.workdir / "plans" / "zz").exists())

    def test_the_body_plan_is_validated_before_anything_else_on_the_approval_and_the_review_open(self) -> None:
        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            for path, make in (("/api/approve", self.approve_body), ("/api/review/open", self.open_body)):
                for name in HOSTILE_NAMES:
                    with self.subTest(path=path, name=name):
                        self.assert_refused(self.post(harness, client, path, make(plan=name)), 400, "PLAN_NAME_INVALID")
                with self.subTest(path=path, name="zz"):
                    self.assert_refused(self.post(harness, client, path, make(plan="zz")), 404, "PLAN_NOT_FOUND")
                for bad in ("", 7, None, ["a"]):
                    with self.subTest(path=path, plan=bad):
                        self.assert_refused(self.post(harness, client, path, make(plan=bad)), 400, "ARGUMENT_INVALID")
                for size in (65, 600):
                    with self.subTest(path=path, size=size):
                        self.assert_refused(self.post(harness, client, path, make(plan="a" * size)), 400, "PLAN_NAME_INVALID")
        self.assert_nothing_written()

    def test_a_post_with_a_plan_and_no_origin_stays_refused(self) -> None:
        """A10: a `Origin` obrigatória vem antes do corpo, com ou sem plano, e nada é gravado."""

        self.add_plan("a", short_plan())
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            for path, make in (("/api/approve", self.approve_body), ("/api/review/open", self.open_body)):
                for plan in ("a", "zz", "..", None):
                    body = make() if plan is None else make(plan=plan)
                    with self.subTest(path=path, plan=plan):
                        self.assert_refused(self.post(harness, client, path, body, origin=False), 403, "UI_ORIGIN_INVALID")
                        foreign = client.request("POST", path, body=json.dumps(body).encode(),
                                                 headers={"Origin": "http://evil.test"})
                        self.assert_refused(foreign, 403, "UI_ORIGIN_INVALID")
            anonymous = Client(harness.port)
            semcookie = anonymous.request("POST", "/api/approve", body=json.dumps(self.approve_body(plan="a")).encode(),
                                          headers={"Origin": f"http://127.0.0.1:{harness.port}"})
            self.assertEqual((semcookie.status, semcookie.code), (401, "UI_TOKEN_INVALID"))
        self.assert_nothing_written()


def voice_plan() -> dict[str, Any]:
    """Plano de 2 s que usa a fonte de áudio `voice`, que o plano da raiz (`simple_plan`) não declara."""

    return base_plan(
        [segment(22, 24, [track(0, 10, source_id="voice")], mode="replace")],
        sources=[{"id": "main", "kind": "video", "path": "sources/main.mp4"},
                 {"id": "voice", "kind": "audio", "path": "sources/voice.wav"}],
    )


class PlanMediaTests(PlanUiTestCase):
    """A1 e A3: estado, quadro, stream, seleção e modo Fonte usam o plano pedido, e sem `plan` a raiz da 2.3.0."""

    def setUp(self) -> None:
        super().setUp()
        self.add_plan("a", voice_plan())

    def test_the_selection_of_the_page_uses_its_plan_and_without_a_plan_the_root(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root_hash, extra_hash = (self.shown(client)["plan_sha256"], self.shown(client, "a")["plan_sha256"])
            root = client.get("/api/selection?start=0&end=7")
            default = client.get("/api/selection?start=0&end=1")
            extra = client.get("/api/selection?start=0&end=2&plan=a")
            beyond = client.get("/api/selection?start=0&end=7&plan=a")
        self.assertEqual((root.status, root.json["data"]["plan_sha256"]), (200, root_hash), root.body)
        self.assertEqual(default.json["data"]["plan_sha256"], root_hash)
        self.assertEqual((extra.status, extra.json["data"]["plan_sha256"]), (200, extra_hash), extra.body)
        # O plano `a` tem 2 s: o trecho de 7 s da raiz não cabe nele.
        self.assertEqual((beyond.status, beyond.code), (400, "ARGUMENT_INVALID"))

    def test_the_frame_and_the_stream_start_inside_the_plan_of_the_page(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root_frame = client.get("/api/frame?t=5&res=1/4")
            extra_frame = client.get("/api/frame?t=1&res=1/4&plan=a")
            root_stream = client.get("/api/stream?t=5&res=1/4")
            extra_stream = client.get("/api/stream?t=1&res=1/4&plan=a")
            # 5 s existem na raiz (7 s) e não no plano `a` (2 s): o instante é conferido contra o plano da página.
            beyond = (client.get("/api/frame?t=5&res=1/4&plan=a"), client.get("/api/stream?t=5&res=1/4&plan=a"))
        for response in (root_frame, extra_frame):
            self.assertEqual(response.status, 200, response.body)
            self.assertTrue(response.body.startswith(b"\xff\xd8"))
        self.assertEqual(float(root_frame.headers["x-editor-start-s"]), 5.0)
        self.assertEqual(float(extra_frame.headers["x-editor-start-s"]), 1.0)
        self.assertEqual((root_stream.status, float(root_stream.headers["x-editor-start-s"])), (200, 5.0))
        self.assertEqual((extra_stream.status, float(extra_stream.headers["x-editor-start-s"])), (200, 1.0))
        self.assertIn(b"ftyp", extra_stream.body[:64])
        for response in beyond:
            self.assertEqual((response.status, response.code), (400, "ARGUMENT_INVALID"))

    def test_the_source_mode_reads_the_sources_of_the_plan_of_the_page(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            extra_hash = self.shown(client, "a")["plan_sha256"]
            selection = client.get("/api/source/selection?source_id=voice&start=0&end=1&plan=a")
            stream = client.get("/api/source/stream?source_id=voice&t=0&res=full&plan=a")
            frame = client.get("/api/source/frame?source_id=main&t=1&res=1/4&plan=a")
            # `voice` só existe no plano `a`: na raiz (sem `plan`) a fonte não está no plano.
            for path in ("/api/source/selection?source_id=voice&start=0&end=1", "/api/source/stream?source_id=voice&t=0&res=full"):
                with self.subTest(path=path):
                    refused = client.get(path)
                    self.assertEqual((refused.status, refused.code), (400, "ARGUMENT_INVALID"))
        self.assertEqual((selection.status, selection.json["data"]["plan_sha256"]), (200, extra_hash), selection.body)
        self.assertEqual((stream.status, stream.body[4:8]), (200, b"ftyp"))
        self.assertEqual((frame.status, frame.body[:2]), (200, b"\xff\xd8"))

    def test_an_invalid_plan_serves_no_media_and_a_hostile_name_reaches_no_process(self) -> None:
        """A11 e A9 nas rotas de mídia: plano quebrado é 409 do estado dele, nome hostil é 400, e nenhum FFmpeg abre."""

        self.add_plan("quebrado", "{ isto não é JSON")
        paths = ("/api/stream?t=0&res=1/4", "/api/frame?t=0&res=1/4", "/api/selection?start=0&end=1",
                 "/api/source/stream?source_id=main&t=0&res=full", "/api/source/frame?source_id=main&t=0&res=full",
                 "/api/source/selection?source_id=main&start=0&end=1")
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            with patch.object(ui_playback, "spawn_ffmpeg", side_effect=AssertionError("abriu processo")):
                for path in paths:
                    with self.subTest(path=path):
                        broken = client.get(f"{path}&plan=quebrado")
                        self.assertEqual((broken.status, broken.code), (409, "PLAN_INVALID"), broken.body)
                        hostile = client.get(f"{path}&plan=..")
                        self.assertEqual((hostile.status, hostile.code), (400, "PLAN_NAME_INVALID"))
                        unknown = client.get(f"{path}&plan=zz")
                        self.assertEqual((unknown.status, unknown.code), (404, "PLAN_NOT_FOUND"))


class PlanReviewTests(PlanUiTestCase):
    """A3, A11 e A14 (o vínculo): o vínculo de revisão é preso ao plano da página e a pré-carga segue os planos exibidos."""

    def setUp(self) -> None:
        super().setUp()
        self.add_plan("a", short_plan())

    def lease_of(self, harness: Harness, response: Response) -> ui_review.Lease:
        """O vínculo que a resposta de `review/open` criou, lido do gerenciador."""

        self.assertEqual(response.status, 200, response.body)
        return harness.server.review._leases[response.json["data"]["lease"]]

    def video(self, client: Client, lease: ui_review.Lease) -> Response:
        """`GET /api/review/video` da janela do quadro 0 do vínculo."""

        return client.get(f"/api/review/video?lease={lease.token}&frame=0")

    def status(self, client: Client, lease: ui_review.Lease) -> Response:
        """`GET /api/review/status` do vínculo (confere a versão vigente do plano dele)."""

        return client.get(f"/api/review/status?lease={lease.token}&frame=0")

    def test_the_lease_keeps_the_plan_of_the_page_and_serves_its_own_windows(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root = self.lease_of(harness, self.open_review(harness, client))
            extra = self.lease_of(harness, self.open_review(harness, client, "a"))
            root_window, extra_window = self.video(client, root), self.video(client, extra)
        self.assertEqual((root.plan, extra.plan), (None, "a"))
        self.assertEqual((root.snapshot.duration_s, extra.snapshot.duration_s), (7.0, 2.0))
        self.assertEqual((root_window.status, extra_window.status), (200, 200))
        # A janela nominal de 5 s: a raiz (7 s) a tem inteira, o plano `a` (2 s) só até o fim dele (quadro 50 a 25 quadros/s).
        self.assertEqual((root_window.headers["x-editor-end-frame"], extra_window.headers["x-editor-end-frame"]), ("125", "50"))

    def test_the_version_of_another_plan_does_not_open_the_review(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root_shown, extra_shown = self.shown(client), self.shown(client, "a")
            for plan, shown in (("a", root_shown), (None, extra_shown)):
                with self.subTest(plan=plan):
                    response = self.open_review(harness, client, plan, **shown)
                    self.assertEqual((response.status, response.code), (409, "APPROVAL_PLAN_CHANGED"), response.body)
            self.assertEqual(harness.server.review._leases, {})

    def test_an_invalid_plan_opens_no_review_and_the_valid_ones_keep_working(self) -> None:
        """A11: o plano quebrado não abre revisão; o resto do trabalho segue."""

        self.add_plan("quebrado", "{ isto não é JSON")
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            with patch.object(ui_playback, "spawn_ffmpeg", side_effect=AssertionError("abriu processo")):
                broken = self.post(harness, client, "/api/review/open", {
                    "plan_sha256": "a" * 64, "sources_fingerprint": "b" * 64, "res": "1/4", "t": "0", "plan": "quebrado"})
            self.assertEqual((broken.status, broken.code), (409, "PLAN_INVALID"), broken.body)
            self.assertEqual(harness.server.review._leases, {})
            self.assertEqual(self.open_review(harness, client, "a").status, 200)

    def test_each_lease_is_checked_against_the_current_version_of_its_own_plan(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            root = self.lease_of(harness, self.open_review(harness, client))
            extra = self.lease_of(harness, self.open_review(harness, client, "a"))
            self.assertEqual((self.status(client, root).status, self.status(client, extra).status), (200, 200))
            # Editar o plano `a` invalida só o vínculo dele; o da raiz continua valendo.
            self.add_plan("a", base_plan([segment(1, 4)]))
            stale = self.status(client, extra)
            self.assertEqual((stale.status, stale.code), (409, "PLAN_INVALID"), stale.body)
            self.assertEqual(self.status(client, root).status, 200)
            # E o inverso: editar a raiz invalida só o vínculo da raiz.
            wait_until(lambda: self.state(client, "?plan=a").json["data"]["plan"]["duration_s"] == 3.0,
                       message="a não revalidou")
            extra = self.lease_of(harness, self.open_review(harness, client, "a"))
            self.write_plan(self.workdir, base_plan([segment(1, 6)]))
            self.assertEqual(self.status(client, root).code, "PLAN_INVALID")
            self.assertEqual(self.status(client, extra).status, 200)

    def test_a_lease_of_a_plan_that_left_plans_is_invalid(self) -> None:
        directory = self.workdir / "plans" / "a"
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            extra = self.lease_of(harness, self.open_review(harness, client, "a"))
            (directory / "plan.json").unlink()
            self.state(client)  # a listagem descarta o contexto do plano que saiu
            gone = self.status(client, extra)
            self.assertEqual((gone.status, gone.code), (409, "PLAN_INVALID"), gone.body)

    def test_the_preload_attends_only_the_plans_displayed_by_a_lease(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            manager = harness.server.review
            self.assertIsNone(manager._preload_target())
            extra = self.lease_of(harness, self.open_review(harness, client, "a"))
            # Só `a` é exibida: a raiz não é alvo da pré-carga.
            self.assertEqual(manager._preload_target().token, extra.token)
            root = self.lease_of(harness, self.open_review(harness, client))
            root.last_seen = extra.last_seen + 1  # o relógio é grosso: o uso mais recente é explícito
            self.assertEqual(manager._preload_target().token, root.token)
            root.last_seen = extra.last_seen - 1
            self.assertEqual(manager._preload_target().token, extra.token)
            self.add_plan("a", base_plan([segment(1, 4)]))
            wait_until(lambda: self.state(client, "?plan=a").json["data"]["plan"]["duration_s"] == 3.0,
                       message="a não revalidou")
            # A versão de `a` mudou: o vínculo antigo não é alvo, mesmo mais recente; a raiz (vigente) continua sendo.
            extra.last_seen = root.last_seen + 1
            self.assertEqual(manager._preload_target().token, root.token)

    def test_the_displayed_set_follows_the_plans_of_the_leases_and_never_the_root_by_default(self) -> None:
        """A14 (conjunto exibido): com só `a` aberta, as janelas da raiz não contam como exibidas."""

        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            manager = harness.server.review
            root_episode = manager._episode_of(harness.server.plan_state.require_review_snapshot(), "full")
            extra = self.lease_of(harness, self.open_review(harness, client, "a", resolution="full"))
            with manager._lock:
                windows, _, _ = manager._displayed()
            extra_windows = {window.content for window in manager._episode(extra).windows}
            root_windows = {window.content for window in root_episode.windows}
            self.assertEqual(windows, extra_windows)
            self.assertTrue(extra_windows.isdisjoint(root_windows))
            self.lease_of(harness, self.open_review(harness, client, resolution="full"))
            with manager._lock:
                both, _, _ = manager._displayed()
            self.assertEqual(both, extra_windows | root_windows)


class PlanCacheCeilingTests(PlanUiTestCase):
    """A14: com só `a` exibida o teto descarta derivados da raiz, e nunca a fonte de plano nenhum."""

    def setUp(self) -> None:
        super().setUp()
        self.add_plan("a", short_plan())

    def serve_window(self, harness: Harness, client: Client, plan: str | None) -> tuple[str, set[Path]]:
        """Abre um vínculo no plano, pede a janela do quadro 0 e devolve o vínculo e as janelas que o cache indexa agora."""

        opened = self.open_review(harness, client, plan, resolution="full")
        self.assertEqual(opened.status, 200, opened.body)
        token = opened.json["data"]["lease"]
        self.assertEqual(client.get(f"/api/review/video?lease={token}&frame=0").status, 200)
        with harness.server.review._lock:
            return token, {item[0] for item in harness.server.review._paths.values()}

    def must_survive(self) -> list[Path]:
        """As fontes dos dois planos e os `plan.json`: nada disso pode sumir."""

        return [self.workdir / "sources" / name for name in ("main.mp4", "logo.png", "voice.wav")] + [
            self.workdir / "plan.json", self.workdir / "plans" / "a" / "plan.json"]

    def test_with_only_the_extra_plan_displayed_the_ceiling_discards_the_root_window_and_no_source(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            token, root_windows = self.serve_window(harness, client, None)
            self.assertEqual(len(root_windows), 1)
            closed = self.post(harness, client, "/api/review/close", {"lease": token})
            self.assertEqual(closed.status, 200, closed.body)
            with patch.object(ui_review, "REVIEW_CACHE_CEILING_BYTES", 1):
                _, after = self.serve_window(harness, client, "a")
            self.assertEqual(len(after), 1)
            self.assertTrue(after.isdisjoint(root_windows), "o teto não descartou a janela da raiz que ninguém exibe")
            self.assertFalse(any(path.exists() for path in root_windows))
            self.assertTrue(all(path.exists() for path in after))
        self.assertTrue(all(path.is_file() for path in self.must_survive()), "o cache apagou uma fonte ou um plano")

    def test_with_the_root_still_displayed_the_ceiling_keeps_its_window(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            _, root_windows = self.serve_window(harness, client, None)
            with patch.object(ui_review, "REVIEW_CACHE_CEILING_BYTES", 1):
                _, after = self.serve_window(harness, client, "a")
            self.assertEqual(len(after), 2)
            self.assertTrue(root_windows < after)
            self.assertTrue(all(path.exists() for path in after))
        self.assertTrue(all(path.is_file() for path in self.must_survive()))


class PlanSlotNamesTests(PlanUiTestCase):
    """Os nomes das vagas legadas por plano: formato fechado, uma por plano e dentro do teto da sessão."""

    BLOCKER = ["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=25", "-f", "rawvideo", "pipe:1"]

    def reap(self, processes: list[Any]) -> None:
        """Mata o que o teste deixou vivo e recolhe o status, sem processo nem aviso para trás."""

        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()

    def test_the_slot_name_carries_the_plan_and_only_valid_plan_names_are_accepted(self) -> None:
        self.assertEqual(ui_playback.slot_kind("stream", None), "stream")
        self.assertEqual(ui_playback.slot_kind("source", "a"), "source:a")
        spawned: list[Any] = []
        self.addCleanup(self.reap, spawned)
        slots = ui_playback.ProcessSlots()
        spawned.append(slots.start("frame:a-1", self.BLOCKER))
        for bad in ("frame:", "frame:A", "frame:..", "frame:a/b", "frame:con", "frame:a:b", "outro:a", ":a", "frame:" + "a" * 65):
            with self.subTest(kind=bad), self.assertRaises(ValueError):
                slots.start(bad, self.BLOCKER)

    def test_one_slot_per_kind_and_plan_replace_only_their_own_and_the_session_ceiling_holds(self) -> None:
        spawned: list[Any] = []
        self.addCleanup(self.reap, spawned)
        slots = ui_playback.ProcessSlots()
        stream_a = slots.start("stream:a", self.BLOCKER)
        stream_b = slots.start("stream:b", self.BLOCKER)
        spawned += [stream_a, stream_b]
        # O pedido novo do mesmo plano substitui o anterior dele; o do outro plano não é tocado.
        newer_a = slots.start("stream:a", self.BLOCKER, replace=True)
        spawned.append(newer_a)
        wait_until(lambda: stream_a.poll() is not None, message="o stream anterior do plano não foi encerrado")
        self.assertIsNone(stream_b.poll())
        third = slots.start("frame:b", self.BLOCKER)
        spawned.append(third)
        # Teto de três por sessão: o quarto, de qualquer plano, é recusado e ninguém é derrubado.
        for kind in ("source:a", "stream", "frame:c"):
            with self.subTest(kind=kind), self.assertRaises(ui_playback.CliError) as refused:
                slots.start(kind, self.BLOCKER)
            self.assertEqual(refused.exception.code, "PLAYBACK_FAILED")
        self.assertTrue(all(process.poll() is None for process in (stream_b, newer_a, third)))
        self.assertEqual(len(slots._by_kind), 3)


class PlanStreamSlotsTests(BigSourceTestCase, PlanUiTestCase):
    """A4: duas páginas do mesmo navegador (uma sessão) em planos diferentes tocam e revisam sem derrubar uma à outra."""

    def setUp(self) -> None:
        super().setUp()
        self.install(self.workdir, self.big_plan(), names=("main.mp4", "logo.png", "voice.wav", "big.mp4"))
        self.add_plan("a", self.big_plan())
        other = self.big_plan()
        other["segments"] = [segment(2, 18)]
        self.add_plan("b", other)

    def alive(self, session: Any, *kinds: str) -> bool:
        """Todas as vagas dadas estão ocupadas por um FFmpeg vivo na sessão."""

        with session.slots._lock:
            return all(kind in session.slots._by_kind and session.slots._by_kind[kind].poll() is None for kind in kinds)

    def test_two_pages_on_two_plans_stream_and_review_together_and_the_ceiling_of_three_holds(self) -> None:
        sockets: list[socket.socket] = []
        self.addCleanup(lambda: [item.close() for item in sockets])
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            page_a = self.open_review(harness, client, "a")
            page_b = self.open_review(harness, client, "b")
            lease_a, lease_b = (harness.server.review._leases[item.json["data"]["lease"]] for item in (page_a, page_b))
            self.assertIs(lease_a.session, lease_b.session)
            session = lease_a.session
            # Cada página toca o stream do plano dela: as duas ficam vivas, em vagas diferentes da mesma sessão.
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=0&res=full&plan=a"))
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=0&res=full&plan=b"))
            wait_until(lambda: self.alive(session, "stream:a", "stream:b"), message="os dois streams não ficaram vivos")
            # As duas revisam: a vaga que sobra atende a janela de cada uma, e nenhum stream cai.
            for lease in (lease_a, lease_b, lease_a):
                window = client.get(f"/api/review/video?lease={lease.token}&frame=0")
                self.assertEqual(window.status, 200, window.body[:200])
                self.assertTrue(self.alive(session, "stream:a", "stream:b"), "uma janela derrubou o stream da outra página")
            # O terceiro stream (a raiz) ocupa a última vaga; o quarto pedido, de qualquer página, é recusado sem matar ninguém.
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=0&res=full"))
            wait_until(lambda: self.alive(session, "stream", "stream:a", "stream:b"), message="o stream da raiz não ficou vivo")
            refused = client.get("/api/frame?t=0&res=full&plan=a")
            self.assertEqual((refused.status, refused.code), (500, "PLAYBACK_FAILED"))
            self.assertTrue(self.alive(session, "stream", "stream:a", "stream:b"))
            with session.slots._lock:
                self.assertEqual(len(session.slots._by_kind), 3)

    def test_a_new_request_of_the_same_plan_replaces_only_its_own_stream(self) -> None:
        sockets: list[socket.socket] = []
        self.addCleanup(lambda: [item.close() for item in sockets])
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            lease = harness.server.review._leases[self.open_review(harness, client, "a").json["data"]["lease"]]
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=0&res=full&plan=a"))
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=0&res=full&plan=b"))
            wait_until(lambda: self.alive(lease.session, "stream:a", "stream:b"), message="os dois streams não ficaram vivos")
            with lease.session.slots._lock:
                first_a = lease.session.slots._by_kind["stream:a"]
            sockets.append(open_slow_stream(harness, client, "/api/stream?t=1&res=full&plan=a"))
            wait_until(lambda: first_a.poll() is not None, message="o stream anterior do plano a não foi substituído")
            wait_until(lambda: self.alive(lease.session, "stream:a", "stream:b"), message="o stream de b caiu ou o novo de a não subiu")


class PlanApprovalTests(PlanUiTestCase):
    """A5, A6, A7, A8 e A11: a aprovação pela interface vai ao plano da página, amarrada à versão exibida."""

    def setUp(self) -> None:
        super().setUp()
        self.add_plan("a", short_plan())
        self.add_plan("b", base_plan([segment(1, 4)]))

    def tree(self) -> dict[str, tuple[bytes, int]]:
        """Conteúdo e `mtime_ns` de todo arquivo do trabalho fora de `sources/` e `.tmp`, para provar o que não foi tocado."""

        found: dict[str, tuple[bytes, int]] = {}
        for path in sorted(self.workdir.rglob("*")):
            relative = path.relative_to(self.workdir).as_posix()
            if path.is_file() and not relative.startswith((".tmp/", "sources/")):
                found[relative] = (path.read_bytes(), path.stat().st_mtime_ns)
        return found

    def approve(self, harness: Harness, client: Client, plan: str | None, **overrides: Any) -> Response:
        """`POST /api/approve` como a página: a versão exibida do plano (a raiz sem o campo `plan`)."""

        body = {**self.shown(client, plan), **overrides}
        if plan is not None:
            body["plan"] = plan
        return self.post(harness, client, "/api/approve", body)

    def seal(self, client: Client, plan: str | None) -> dict[str, Any]:
        """A situação da aprovação que o estado informa para o plano pedido."""

        return self.state(client, "" if plan is None else f"?plan={plan}").json["data"]["approval"]

    def test_approving_the_selected_plan_writes_only_its_approval_and_the_others_stay_byte_for_byte(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            before = self.tree()
            response = self.approve(harness, client, "a")
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(set(response.json["data"]), {"approved_at", "plan_sha256"})
            after = self.tree()
            record = json.loads((self.workdir / "plans" / "a" / "approval.json").read_text(encoding="utf-8"))
            self.assertEqual(record["plan_sha256"], self.shown(client, "a")["plan_sha256"])
            self.assertEqual(record["approved_at"], response.json["data"]["approved_at"])
        self.assertEqual(set(after) - set(before), {"plans/a/approval.json"})
        self.assertEqual({name: after[name] for name in before}, before, "algum outro arquivo foi tocado")
        for secret in ("approval.json", str(self.workdir), "plans/", "\\\\"):
            self.assertNotIn(secret, response.body.decode("utf-8"))
        self.assertFalse((self.workdir / "approval.json").exists())
        self.assertFalse((self.workdir / "plans" / "b" / "approval.json").exists())

    def test_the_root_is_approved_the_same_way_and_the_extra_plans_stay_untouched(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            before = self.tree()
            response = self.approve(harness, client, None)
            self.assertEqual(response.status, 200, response.body)
            after = self.tree()
        self.assertEqual(set(after) - set(before), {"approval.json"})
        self.assertEqual({name: after[name] for name in before}, before)

    def test_the_seal_shows_the_approval_of_the_plan_on_the_page_and_never_another_plan(self) -> None:
        """A6: o estado de cada plano traz a aprovação dele; aprovar `a` não acende o selo da raiz nem o de `b`."""

        (self.workdir / "plans" / "b" / "approval.json").write_bytes(b'{"de":"outro plano"}')
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            self.assertEqual(self.seal(client, None), {"state": "none", "approved_at": None})
            self.assertEqual(self.seal(client, "a"), {"state": "none", "approved_at": None})
            self.assertEqual(self.seal(client, "b"), {"state": "stale", "approved_at": None})
            approved = self.approve(harness, client, "a").json["data"]["approved_at"]
            self.assertEqual(self.seal(client, "a"), {"state": "current", "approved_at": approved})
            self.assertEqual(self.seal(client, None), {"state": "none", "approved_at": None})
            self.assertEqual(self.seal(client, "b"), {"state": "stale", "approved_at": None})

    def test_a_plan_edited_after_it_was_shown_is_refused_without_writing(self) -> None:
        """A7: a versão de `a` muda entre exibir e aprovar: `APPROVAL_PLAN_CHANGED`, nada gravado."""

        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            shown = self.shown(client, "a")
            before = self.tree()
            self.add_plan("a", base_plan([segment(1, 4)]))
            refused = self.post(harness, client, "/api/approve", {**shown, "plan": "a"})
            self.assertEqual((refused.status, refused.code), (409, "APPROVAL_PLAN_CHANGED"), refused.body)
            after = self.tree()
        after.pop("plans/a/plan.json")
        before.pop("plans/a/plan.json")
        self.assertEqual(after, before)
        self.assertFalse((self.workdir / "plans" / "a" / "approval.json").exists())
        # `tree()` ignora `.tmp`: a recusa também não deixa temporário de publicação para trás.
        self.assertEqual(list((self.workdir / ".tmp").glob(".approval-*")), [])

    def test_the_hash_of_another_plan_does_not_approve_this_one(self) -> None:
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            before = self.tree()
            for plan, other in (("a", None), ("a", "b"), (None, "a")):
                with self.subTest(plan=plan, other=other):
                    refused = self.approve(harness, client, plan, **self.shown(client, other))
                    self.assertEqual((refused.status, refused.code), (409, "APPROVAL_PLAN_CHANGED"), refused.body)
            self.assertEqual(self.tree(), before)

    def test_a_source_id_in_conflict_refuses_the_approval_of_any_plan_without_writing(self) -> None:
        """A8: `a` e a raiz dão ao mesmo `source_id` arquivos diferentes: `SOURCE_ID_CONFLICT`, também ao aprovar a raiz."""

        shutil.copy2(self.workdir / "sources" / "main.mp4", self.workdir / "sources" / "outro.mp4")
        conflicting = short_plan()
        conflicting["sources"] = [{"id": "main", "kind": "video", "path": "sources/outro.mp4"}]
        self.add_plan("a", conflicting)
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            before = self.tree()
            for plan in ("a", None, "b"):
                with self.subTest(plan=plan):
                    refused = self.approve(harness, client, plan)
                    self.assertEqual((refused.status, refused.code), (409, "SOURCE_ID_CONFLICT"), refused.body)
                    for secret in (str(self.workdir), "outro.mp4", "sources/"):
                        self.assertNotIn(secret, refused.body.decode("utf-8"))
            self.assertEqual(self.tree(), before)
            self.assertEqual(list((self.workdir / ".tmp").glob(".approval-*")), [])

    def test_an_unsafe_plans_folder_refuses_the_approval_of_the_root_too(self) -> None:
        elsewhere = self.workdir / "elsewhere" / "plans"
        elsewhere.mkdir(parents=True)
        shutil.rmtree(self.workdir / "plans")
        make_junction(self.workdir / "plans", elsewhere)
        with serving(self.workdir) as harness:
            client = harness.client()
            shown = self.shown(client)
            refused = self.post(harness, client, "/api/approve", shown)
            self.assertEqual((refused.status, refused.code), (409, "WORKDIR_INVALID"), refused.body)
        self.assertFalse((self.workdir / "approval.json").exists())

    def test_an_invalid_plan_opens_no_approval(self) -> None:
        """A11: plano ilegível no seletor: o estado dele não traz versão exibida e aprovar nele é recusado sem gravar."""

        self.add_plan("quebrado", "{ isto não é JSON")
        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            data = self.state(client, "?plan=quebrado").json["data"]
            self.assertEqual((data["state"], data["plan"]), ("invalid", None))
            before = self.tree()
            refused = self.post(harness, client, "/api/approve", {
                "plan_sha256": "a" * 64, "sources_fingerprint": "b" * 64, "plan": "quebrado"})
            self.assertEqual((refused.status, refused.code), (409, "PLAN_INVALID"), refused.body)
            self.assertEqual(self.tree(), before)

    def test_a_request_without_a_plan_approves_the_root_as_in_230(self) -> None:
        """A1: sem `plan` no corpo a aprovação é a da raiz, com o mesmo corpo e a mesma resposta da 2.3.0."""

        with serving(self.workdir) as harness:
            client = harness.client()
            self.settled(client)
            response = self.post(harness, client, "/api/approve", self.shown(client))
            self.assertEqual(response.status, 200, response.body)
            self.assertEqual(response.json["command"], "ui approve")
        self.assertTrue((self.workdir / "approval.json").is_file())
        self.assertFalse((self.workdir / "plans" / "a" / "approval.json").exists())
