"""Phase 13, passo 1: `profile.letterbox`, `profile.grain` e `profile.vignette` no plano.

Cobre A3 (letterbox fora do 16:9 ou com outro valor), A6 (aviso de caixa sobre a borda da faixa, sem
bloquear), A10 (faixas de grão e vinheta e campo desconhecido) e a caixa padrão das legendas dentro
da área visível (base de A4). Sem mídia real: o inspetor de mídia é simulado e o espião prova que a
recusa vem antes dele.
"""

from __future__ import annotations

import dataclasses
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from editor.contracts import CliError
from editor.media import MediaMetadata
from editor.plan import schema
from editor.plan.validation import load_validated_plan, validate_plan
from editor.render.preview import render_preview
from tests import test_reframe as helpers
from tests.test_text_style import text_layer


def plan_with_profile(aspect_ratio: str = "16:9", **profile_extra: Any) -> dict[str, Any]:
    """Plano de um segmento 1920x1080 com o `profile` acrescido dos campos da phase 13."""

    return helpers.plan_document(
        aspect_ratio,
        [{"source": "1920x1080", "fit": "crop" if aspect_ratio != "16:9" else "preserve"}],
        **profile_extra,
    )


def inspect_with_audio(path: Path, **kwargs: Any) -> MediaMetadata:
    """Metadados simulados de `<L>x<A>.mp4` com áudio AAC, para o plano aceitar legendas."""

    metadata = helpers.fake_inspect_by_name(path, **kwargs)
    return dataclasses.replace(metadata, audio_codec="aac", sample_rate=48_000, channels=2)


def plan_with_captions(**style_extra: Any) -> dict[str, Any]:
    """Plano 16:9 com letterbox, áudio da própria fonte e uma legenda, com o estilo acrescido de `style_extra`."""

    plan = plan_with_profile(letterbox="2.39:1")
    plan["segments"][0]["audio"] = {
        "mode": "keep",
        "tracks": [{"source_id": "src1920x1080", "in_s": 0, "out_s": 2, "gain_db": 0}],
    }
    plan["captions"] = {
        "style": {"font": "Arial", "size_px": 32, "color": "#FFFFFF", **style_extra},
        "items": [{"source_id": "src1920x1080", "in_s": 0, "out_s": 1, "text": "oi"}],
    }
    return plan


class FinishPlanTests(helpers.GridCase):
    """Valida os três campos novos do `profile` e o aviso de borda da faixa."""

    def validate(self, plan: dict[str, Any], inspector: Any = helpers.fake_inspect_by_name) -> dict[str, Any]:
        """Valida com metadados simulados e devolve o envelope público."""

        workdir = self.fake_media_workdir(plan)
        with patch("editor.plan.validation.media.inspect_source", side_effect=inspector):
            return validate_plan(workdir)

    def assert_invalid_before_media(self, plan: dict[str, Any], message: str) -> None:
        """A recusa é `PLAN_INVALID` com a mensagem dada e acontece sem consultar a mídia."""

        workdir = self.new_workdir(plan)
        with patch("editor.plan.validation.media.inspect_source") as inspect:
            with self.assertRaises(CliError) as raised:
                validate_plan(workdir)
        self.assertEqual(raised.exception.code, "PLAN_INVALID")
        self.assertIn(message, raised.exception.message)
        inspect.assert_not_called()

    def test_valid_profile_is_accepted_without_changing_the_envelope(self) -> None:
        """Os três campos válidos passam, e sem aviso o envelope não ganha campo."""

        profile = self.validate(plan_with_profile(letterbox="2.39:1", grain=20, vignette=0.5))["profile"]
        self.assertNotIn("letterbox_warnings", profile)
        self.assertEqual((profile["full_width"], profile["full_height"]), (1920, 1080))
        for extra in ({"grain": 1}, {"vignette": 0}, {"vignette": 1}, {"vignette": 1.0, "grain": 10}):
            with self.subTest(extra=extra):
                self.assertNotIn("letterbox_warnings", self.validate(plan_with_profile(**extra))["profile"])
        vertical = self.validate(plan_with_profile("9:16", grain=5, vignette=0.2))["profile"]
        self.assertEqual(vertical["aspect_ratio"], "9:16")

    def test_letterbox_outside_landscape_or_with_other_value_is_plan_invalid(self) -> None:
        """A3: letterbox só no 16:9 e só "2.39:1"; as demais formas são recusadas antes da mídia."""

        for aspect_ratio in ("9:16", "1:1", "4:5"):
            with self.subTest(aspect_ratio=aspect_ratio):
                self.assert_invalid_before_media(
                    plan_with_profile(aspect_ratio, letterbox="2.39:1"),
                    "profile.letterbox só é aceito com aspect_ratio 16:9",
                )
        for value in ("2.35:1", "16:9", "", "2.39", None, True, 2.39, ["2.39:1"], {"ratio": "2.39:1"}):
            with self.subTest(value=value):
                self.assert_invalid_before_media(
                    plan_with_profile(letterbox=value), "profile.letterbox só aceita o valor 2.39:1"
                )

    def test_grain_and_vignette_out_of_range_or_unknown_field_are_plan_invalid(self) -> None:
        """A10: grão inteiro de 1 a 20, vinheta finita de 0 a 1 e allowlist fechada do `profile`."""

        for value in (0, 21, -1, 1.5, "5", None, True, False, [3]):
            with self.subTest(grain=value):
                self.assert_invalid_before_media(
                    plan_with_profile(grain=value), "profile.grain deve ser um inteiro entre 1 e 20"
                )
        for value in (-0.01, 1.01, 2, "0.5", None, True, False, [0.5]):
            with self.subTest(vignette=value):
                self.assert_invalid_before_media(
                    plan_with_profile(vignette=value), "profile.vignette deve ser um número entre 0 e 1"
                )
        for value in (float("nan"), float("inf")):
            # Constantes não finitas já são recusadas na leitura do JSON, antes do perfil.
            for field in ("grain", "vignette"):
                with self.subTest(field=field, value=value):
                    workdir = self.new_workdir(plan_with_profile(**{field: value}))
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                    self.assertEqual(raised.exception.code, "PLAN_INVALID")
        for field in ("sepia", "letterbox_ratio", "Grain"):
            with self.subTest(field=field):
                self.assert_invalid_before_media(
                    plan_with_profile(**{field: 1}), "campo não permitido em profile"
                )

    def test_render_preview_refuses_invalid_finish_fields_before_media_and_without_output(self) -> None:
        """A3/A10 (ramo "renderizado"): `render_preview` recusa com `PLAN_INVALID`, sem consultar a mídia nem gravar `preview.mp4`."""

        cases = (
            ("letterbox em 9:16", plan_with_profile("9:16", letterbox="2.39:1")),
            ("letterbox com outro valor", plan_with_profile(letterbox="2.35:1")),
            ("grain acima da faixa", plan_with_profile(grain=schema.GRAIN_MAX + 1)),
            ("vignette acima da faixa", plan_with_profile(vignette=1.5)),
            ("campo desconhecido", plan_with_profile(sepia=1)),
        )
        for name, plan in cases:
            with self.subTest(caso=name):
                workdir = self.new_workdir(plan)
                with patch("editor.plan.validation.media.inspect_source") as inspect:
                    with self.assertRaises(CliError) as raised:
                        render_preview(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                inspect.assert_not_called()
                self.assertFalse((workdir / "preview.mp4").exists())

    def test_vignette_angle_stays_under_the_ceiling(self) -> None:
        """A escala da vinheta é proporcional: 0 não tem efeito e 1 chega ao teto de π/4, sem passar dele."""

        self.assertEqual(schema.vignette_angle_rad(0), 0)
        self.assertAlmostEqual(schema.vignette_angle_rad(1), schema.VIGNETTE_MAX_ANGLE_RAD)
        self.assertAlmostEqual(schema.vignette_angle_rad(0.5), schema.VIGNETTE_MAX_ANGLE_RAD / 2)

    def test_default_caption_box_moves_into_the_visible_area_only_with_letterbox(self) -> None:
        """A4 (plano): a caixa padrão da legenda fica entre as faixas com letterbox e é a de sempre sem ele."""

        band = schema.LETTERBOX_BAND_FRACTION
        self.assertAlmostEqual(band, 0.1281, places=4)
        base = schema.DEFAULT_CAPTION_BOXES["16:9"]
        visible = schema.letterbox_visible_box(base)
        self.assertEqual((visible["x"], visible["width"]), (base["x"], base["width"]))
        self.assertGreaterEqual(visible["y"], band)
        self.assertLessEqual(visible["y"] + visible["height"], 1 - band)

        workdir = self.fake_media_workdir(plan_with_captions())
        with patch("editor.plan.validation.media.inspect_source", side_effect=inspect_with_audio):
            _, private = load_validated_plan(workdir)
        style = private["_captions"]["style"]
        self.assertEqual({key: style[key] for key in visible}, visible)

        plain = plan_with_captions()
        plain["profile"] = {"aspect_ratio": "16:9"}
        workdir = self.fake_media_workdir(plain)
        with patch("editor.plan.validation.media.inspect_source", side_effect=inspect_with_audio):
            _, private = load_validated_plan(workdir)
        style = private["_captions"]["style"]
        self.assertEqual({key: style[key] for key in base}, base)

    def test_warning_lists_only_boxes_that_cross_a_band_edge(self) -> None:
        """A6: caixa explícita que cruza a borda avisa (índice 1-based e bordas) e a validação segue com sucesso."""

        band = schema.LETTERBOX_BAND_FRACTION
        plan = plan_with_profile(letterbox="2.39:1")
        plan["layers"] = [
            text_layer(y=0.02, height=0.05),             # inteira sobre a faixa de cima: sem aviso
            text_layer(y=band - 0.05, height=0.1),       # cruza a borda de cima
            text_layer(y=0.4, height=0.2),               # inteira na área visível: sem aviso
            text_layer(y=1 - band - 0.05, height=0.1),   # cruza a borda de baixo
            text_layer(y=0.0, height=1.0),               # cruza as duas
        ]
        profile = self.validate(plan)["profile"]
        self.assertEqual(
            profile["letterbox_warnings"],
            [
                {"kind": "layer", "layer": 2, "edges": ["top"]},
                {"kind": "layer", "layer": 4, "edges": ["bottom"]},
                {"kind": "layer", "layer": 5, "edges": ["top", "bottom"]},
            ],
        )
        without_letterbox = plan_with_profile()
        without_letterbox["layers"] = plan["layers"]
        self.assertNotIn("letterbox_warnings", self.validate(without_letterbox)["profile"])

    def test_explicit_caption_box_over_the_band_warns_and_default_does_not(self) -> None:
        """A6/A4: legenda com caixa explícita sobre a borda avisa; sem caixa explícita não avisa."""

        band = schema.LETTERBOX_BAND_FRACTION
        crossing = self.validate(
            plan_with_captions(y=1 - band - 0.05, height=0.1), inspect_with_audio
        )["profile"]
        self.assertEqual(crossing["letterbox_warnings"], [{"kind": "captions", "edges": ["bottom"]}])
        default = self.validate(plan_with_captions(), inspect_with_audio)["profile"]
        self.assertNotIn("letterbox_warnings", default)


if __name__ == "__main__":
    unittest.main()
