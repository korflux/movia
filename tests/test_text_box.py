"""Testes da phase 20 (passo 2): `layers[].box`, a caixa de fundo da camada de texto (A1 e A2 da spec).

Validação sem mídia real: o inspetor de mídia é simulado ou espião, como em `tests/test_text_style.py`, de onde vêm os
helpers de camada e de plano. O desenho da caixa no grafo é do passo 3 (`tests/test_text_style.py`) e o da legenda,
do passo 4; o `box` de `captions.style` é provado em `tests/test_captions_plan.py`.

A1: `box: {}` vale com os padrões (cor `#000000`, opacidade 1, folga 10 px) e só a camada que o declara entra no mapa.
A2: faixas, tipos, campo desconhecido e camadas `image`/`video` recusados com `PLAN_INVALID` antes da mídia, sem
ecoar o valor recebido.
"""

from __future__ import annotations

from typing import Any
import unittest
from unittest.mock import patch

from editor.contracts import CliError
from editor.plan import schema as plan_schema
from editor.plan.canonical import canonical_sha256
from editor.plan.validation import load_validated_plan, validate_plan
from tests import test_reframe as reframe_helpers
from tests.test_text_style import plan_with_layers, text_layer


class TextBoxValidationTests(reframe_helpers.GridCase):
    """A1 e A2: `layers[].box` aceito com padrões e faixas, e recusado fora delas."""

    def load_with_fake_media(self, plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Valida o plano com metadados simulados (sem FFprobe) e devolve o documento e o resultado interno."""

        workdir = self.fake_media_workdir(plan)
        with patch("editor.plan.validation.media.inspect_source", side_effect=reframe_helpers.fake_inspect_by_name):
            return load_validated_plan(workdir)

    def test_a1_empty_box_takes_the_defaults_and_only_declaring_layers_are_indexed(self) -> None:
        """A1: `box: {}` vale cor `#000000`, opacidade 1 e folga 10; a camada sem `box` não entra no mapa."""

        plan = plan_with_layers([text_layer(), text_layer(box={})])
        _, validation = self.load_with_fake_media(plan)

        self.assertEqual(validation["_text_styles"], {1: {"box": {"color": "#000000", "opacity": 1.0, "padding_px": 10}}})
        self.assertEqual(
            (plan_schema.DEFAULT_BOX_COLOR, plan_schema.DEFAULT_BOX_OPACITY, plan_schema.DEFAULT_BOX_PADDING_PX),
            ("#000000", 1.0, 10),
        )

    def test_explicit_values_are_kept_and_the_hash_is_the_document_hash(self) -> None:
        """Valores explícitos passam (opacidade arredondada a 6 casas); o hash é o do documento e difere do plano sem `box`."""

        base = plan_with_layers([text_layer()])
        boxed = plan_with_layers([text_layer(box={"color": "#1A2B3C", "opacity": 0.12345678, "padding_px": 24})])
        _, validation = self.load_with_fake_media(boxed)

        self.assertEqual(
            validation["_text_styles"][0]["box"], {"color": "#1A2B3C", "opacity": 0.123457, "padding_px": 24}
        )
        self.assertEqual(validation["plan_sha256"], canonical_sha256(boxed))
        self.assertNotEqual(validation["plan_sha256"], canonical_sha256(base))
        self.assertEqual(self.load_with_fake_media(base)[1]["_text_styles"], {})

    def test_a2_accepted_boundary_values(self) -> None:
        """A2: opacidade 0, 0,5 e 1, folga 0 e 100 e cor `#1A2B3C` são aceitas e normalizadas."""

        accepted = [
            ({"opacity": 0}, {"opacity": 0.0}),
            ({"opacity": 1}, {"opacity": 1.0}),
            ({"opacity": 0.5}, {"opacity": 0.5}),
            ({"padding_px": 0}, {"padding_px": 0}),
            ({"padding_px": 100}, {"padding_px": 100}),
            ({"color": "#1A2B3C"}, {"color": "#1A2B3C"}),
        ]
        for given, expected in accepted:
            with self.subTest(box=given):
                _, validation = self.load_with_fake_media(plan_with_layers([text_layer(box=given)]))
                self.assertEqual(
                    validation["_text_styles"][0]["box"],
                    {"color": "#000000", "opacity": 1.0, "padding_px": 10, **expected},
                )
        self.assertEqual((plan_schema.BOX_OPACITY_MIN, plan_schema.BOX_OPACITY_MAX), (0.0, 1.0))
        self.assertEqual((plan_schema.BOX_PADDING_MIN, plan_schema.BOX_PADDING_MAX), (0, 100))

    def test_a2_every_violation_is_plan_invalid_before_probing_media_and_never_echoes_the_value(self) -> None:
        """A2: cada recusa é `PLAN_INVALID`, sem chamar o inspetor de mídia e sem repetir o valor na mensagem."""

        sentinel = "VALOR-RECUSADO-123"
        opacity_range = "O campo layers[].box.opacity deve estar entre 0 e 1."
        padding = "O campo layers[].box.padding_px deve ser um inteiro entre 0 e 100."
        color = "O campo layers[].box.color deve estar no formato hexadecimal #RRGGBB."
        not_object = "deve ser um objeto JSON."
        cases: list[tuple[str, Any, str]] = [
            ("opacity -0,01", {"opacity": -0.01}, opacity_range),
            ("opacity 1,01", {"opacity": 1.01}, opacity_range),
            ("opacity texto", {"opacity": "1"}, "deve ser um número finito."),
            ("opacity booleana", {"opacity": True}, "deve ser um número finito."),
            ("opacity nula", {"opacity": None}, "deve ser um número finito."),
            ("padding -1", {"padding_px": -1}, padding),
            ("padding 101", {"padding_px": 101}, padding),
            ("padding 2,5", {"padding_px": 2.5}, padding),
            ("padding 5.0", {"padding_px": 5.0}, padding),
            ("padding texto", {"padding_px": "10"}, padding),
            ("padding booleano", {"padding_px": True}, padding),
            ("color curta", {"color": "#FFF"}, color),
            ("color nome", {"color": "red"}, color),
            ("color não hexadecimal", {"color": "#GG0000"}, color),
            ("color quebra de linha final", {"color": "#112233\n"}, color),
            ("color injeção de filtro", {"color": "#000000,drawtext"}, color),
            ("color nula", {"color": None}, color),
            ("campo desconhecido", {"radius_px": 4}, "campo não permitido em layers[].box"),
            ("box true", True, not_object),
            ("box null", None, not_object),
            ("box lista", [], not_object),
            ("box texto", "preto", not_object),
        ]
        for name, box, expected in cases:
            with self.subTest(case=name):
                workdir = self.new_workdir(plan_with_layers([text_layer(box=box)]))  # nenhuma fonte em disco
                with patch("editor.plan.validation.media.inspect_source") as inspect:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertIn(expected, raised.exception.message)
                inspect.assert_not_called()
        for box in (
            {"opacity": sentinel}, {"padding_px": sentinel}, {"color": sentinel}, {sentinel: 1},
        ):
            with self.subTest(echo=sorted(box)):
                workdir = self.new_workdir(plan_with_layers([text_layer(box=box)]))
                with self.assertRaises(CliError) as raised:
                    validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn(sentinel, raised.exception.message)

    def test_a2_box_is_refused_on_image_and_video_layers_before_probing_media(self) -> None:
        """A2: `box: {}` em camada `image` ou `video` é campo não permitido (a allowlist do tipo não o lista)."""

        geometry = {"start_s": 0.2, "end_s": 1.3, "x": 0.1, "y": 0.1, "width": 0.3, "height": 0.3}
        layers = {
            "image": {"type": "image", "source_id": "logo", "fit": "contain", **geometry},
            "video": {"type": "video", "source_id": "clip", "in_s": 0, "out_s": 1.1, "fit": "crop", **geometry},
        }
        for layer_type, layer in layers.items():
            with self.subTest(layer=layer_type):
                workdir = self.new_workdir(plan_with_layers([{**layer, "box": {}}]))
                with patch("editor.plan.validation.media.inspect_source") as inspect:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertIn("O plano contém campo não permitido em layers[].", raised.exception.message)
                inspect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
