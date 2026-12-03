"""Testes da T7 da phase 5: sombra e contorno na camada de texto (A12 e decisão 18 da spec).

Cobre, nesta ordem:

1. Validação: `layers[].shadow` e `layers[].outline` normalizados com os padrões, hash canônico
   diferente do plano sem eles e cada violação recusada com `PLAN_INVALID` ANTES de inspecionar
   mídia (o inspetor de mídia é um espião e nenhuma fonte existe em disco), inclusive em camadas
   `image` e `video`, que não aceitam os campos.
2. Grafo: sem estilo o `filter_complex` da full é o de antes (hash dos goldens da T3), o contorno é o
   `borderw` do `drawtext`, a sombra é uma superfície própria desfocada e composta atrás do texto, e
   a preview escala todos os valores em pixels pela mesma regra do `size_px`.
3. Render real: uma só fonte clara com seis letreiros "I" lado a lado (um por cenário), renderizada
   em preview e full, 16:9 e 9:16. O "I" em Arial Bold é uma haste vertical, então contorno e sombra
   aparecem como faixas de largura conhecida ao lado dela e são medidas em pixels de quadros brutos
   (nada de comparar hash de MP4, que é com perda).
4. Fim do texto (E8, A1 da phase 10): o texto da camada e da legenda cobre o último quadro de saída com tempo
   menor que `end_s` e o primeiro quadro continua o mesmo, em preview e full a 29,97, 30 e 25 quadros por
   segundo (a 25 é a preservação). Fonte preta, texto branco, quadros lidos um a um.

Medição: o quadro é lido em RGB e a luma é recalculada; a haste é o retângulo de pixels brancos
dentro da caixa do letreiro. Contorno vermelho (luma ~76) e sombra (cinza ~112, ou vermelha) são
"escuros" (luma abaixo de 150) contra o fundo claro (224). Tolerância de 2 px nas larguras das
faixas: a borda de cada faixa tem um pixel de anti-aliasing e o x264 em crf 23 espalha o croma em
blocos de 2 px. A razão entre preview e full usa a tolerância da spec (A6/A12): 2% da largura do
quadro.

A fonte e os quadros são gerados aqui por `ffmpeg -f lavfi`, numa pasta descartável removida ao final.
"""

from __future__ import annotations

import copy
from fractions import Fraction
import hashlib
import json
import math
import re
from pathlib import Path
import subprocess
import unittest
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from editor.contracts import CliError
from editor.integrity.approval import approve_workdir
from editor.plan import schema as plan_schema
from editor.plan.canonical import canonical_sha256
from editor.plan.validation import load_validated_plan, validate_plan
from editor.render import glyphs
from editor.render.ffmpeg_graph import SHADOW_SIGMA_PER_BLUR_PX, _scaled_style_pixels, build_ffmpeg_graph
from editor.render.full import render_full
from editor.render.preview import render_preview
from tests import test_reframe as reframe_helpers
from tests.test_preview_render import (
    GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_1280,
    WORKFLOW_PLAN,
    copy_workflow,
    with_full_width,
    workspace_tempdir,
)
from tests.support import remove_tree, require_fixtures, require_tools, without_frame_grid, without_position_retiming


PROJECT_ROOT = Path(__file__).resolve().parents[1]


# --- Camada de texto de referência e helpers de plano ---------------------------------------------


def text_layer(**extra: Any) -> dict[str, Any]:
    """Camada de texto válida e simples; `extra` acrescenta (ou troca) campos, como `shadow` e `outline`."""

    return {
        "type": "text", "start_s": 0.2, "end_s": 1.3,
        "x": 0.1, "y": 0.5, "width": 0.8, "height": 0.2,
        "text": "Estilo", "font": "Arial", "size_px": 60,
        "color": "#FFFFFF", "align": "center", "wrap": True,
        **extra,
    }


def plan_with_layers(layers: list[dict[str, Any]]) -> dict[str, Any]:
    """Plano 16:9 de um segmento mudo de 2 s sobre a fonte simulada `1920x1080` com as camadas dadas."""

    plan = reframe_helpers.plan_document("16:9", [{"source": "1920x1080", "fit": "preserve"}])
    plan["layers"] = layers
    return plan


# --- 1. Validação ----------------------------------------------------------------------------------


class TextStyleValidationTests(reframe_helpers.GridCase):
    """Cobre a validação: normalização, hash canônico e violações recusadas antes da mídia."""

    def load_with_fake_media(self, plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Valida o plano com metadados simulados (sem FFprobe) e devolve o documento e o resultado interno."""

        workdir = self.fake_media_workdir(plan)
        with patch("editor.plan.validation.media.inspect_source", side_effect=reframe_helpers.fake_inspect_by_name):
            return load_validated_plan(workdir)

    def test_defaults_are_applied_and_indexed_by_layer(self) -> None:
        """`color` e `opacity` da sombra e `color` do contorno assumem os padrões; só camadas com estilo entram."""

        plan = plan_with_layers([
            text_layer(),
            text_layer(
                shadow={"offset_x_px": 4, "offset_y_px": -6, "blur_px": 8},
                outline={"width_px": 3},
            ),
            text_layer(outline={"width_px": 2, "color": "#ff0000"}),
        ])
        _, validation = self.load_with_fake_media(plan)

        self.assertEqual(
            validation["_text_styles"],
            {
                1: {
                    "shadow": {
                        "offset_x_px": 4, "offset_y_px": -6, "blur_px": 8,
                        "color": plan_schema.DEFAULT_SHADOW_COLOR, "opacity": plan_schema.DEFAULT_SHADOW_OPACITY,
                    },
                    "outline": {"width_px": 3, "color": plan_schema.DEFAULT_OUTLINE_COLOR},
                },
                2: {"outline": {"width_px": 2, "color": "#ff0000"}},
            },
        )
        self.assertEqual((plan_schema.DEFAULT_SHADOW_COLOR, plan_schema.DEFAULT_SHADOW_OPACITY), ("#000000", 0.5))
        self.assertEqual(plan_schema.DEFAULT_OUTLINE_COLOR, "#000000")
        self.assertEqual(validation["layer_count"], 3)

    def test_explicit_values_and_rounding_are_kept(self) -> None:
        """Valores explícitos passam como escritos e a opacidade é arredondada a 6 casas como os demais números."""

        plan = plan_with_layers([text_layer(shadow={
            "offset_x_px": 10, "offset_y_px": 12, "blur_px": 5, "color": "#112233", "opacity": 0.12345678,
        })])
        _, validation = self.load_with_fake_media(plan)

        self.assertEqual(
            validation["_text_styles"][0]["shadow"],
            {"offset_x_px": 10, "offset_y_px": 12, "blur_px": 5, "color": "#112233", "opacity": 0.123457},
        )

    def test_plans_without_style_have_no_style_and_the_hash_is_the_document_hash(self) -> None:
        """Sem `shadow` e `outline` o mapa é vazio; com eles o hash difere e continua sendo o do documento."""

        base = plan_with_layers([text_layer()])
        shadowed = plan_with_layers([text_layer(shadow={"offset_x_px": 1, "offset_y_px": 1, "blur_px": 0})])
        outlined = plan_with_layers([text_layer(outline={"width_px": 1})])
        moved = plan_with_layers([text_layer(shadow={"offset_x_px": 2, "offset_y_px": 1, "blur_px": 0})])

        results = [self.load_with_fake_media(plan)[1] for plan in (base, shadowed, outlined, moved)]

        self.assertEqual(results[0]["_text_styles"], {})
        self.assertEqual(results[0]["plan_sha256"], canonical_sha256(base))
        self.assertEqual(len({result["plan_sha256"] for result in results}), 4)
        # O envelope público não ganha campo novo: o estilo normalizado é privado, como o caminho da fonte.
        public = validate_plan_public(self, shadowed)
        self.assertNotIn("_text_styles", public)

    def test_boundary_values_are_accepted(self) -> None:
        """Os extremos de cada faixa são válidos: offsets -100 e 100, blur 0 e 50, opacidade 0 e 1, largura 1 e 30."""

        plan = plan_with_layers([
            text_layer(
                shadow={"offset_x_px": plan_schema.SHADOW_OFFSET_MIN, "offset_y_px": plan_schema.SHADOW_OFFSET_MAX,
                        "blur_px": plan_schema.SHADOW_BLUR_MIN, "opacity": 0},
                outline={"width_px": plan_schema.OUTLINE_WIDTH_MIN},
            ),
            text_layer(
                shadow={"offset_x_px": plan_schema.SHADOW_OFFSET_MAX, "offset_y_px": plan_schema.SHADOW_OFFSET_MIN,
                        "blur_px": plan_schema.SHADOW_BLUR_MAX, "opacity": 1},
                outline={"width_px": plan_schema.OUTLINE_WIDTH_MAX},
            ),
        ])
        _, validation = self.load_with_fake_media(plan)

        low, high = validation["_text_styles"][0], validation["_text_styles"][1]
        self.assertEqual((low["shadow"]["opacity"], high["shadow"]["opacity"]), (0.0, 1.0))
        self.assertEqual((low["outline"]["width_px"], high["outline"]["width_px"]), (1, 30))
        self.assertEqual((plan_schema.SHADOW_OFFSET_MIN, plan_schema.SHADOW_OFFSET_MAX), (-100, 100))
        self.assertEqual((plan_schema.SHADOW_BLUR_MIN, plan_schema.SHADOW_BLUR_MAX), (0, 50))
        self.assertEqual((plan_schema.OUTLINE_WIDTH_MIN, plan_schema.OUTLINE_WIDTH_MAX), (1, 30))

    def test_every_violation_is_plan_invalid_before_probing_media(self) -> None:
        """Cada regra recusa com `PLAN_INVALID` e mensagem segura sem chamar o inspetor de mídia.

        Nenhuma fonte existe em disco: se a validação chegasse à mídia (ou à resolução da fonte
        textual), o erro seria outro. O espião `inspect_source` também não pode ser chamado.
        """

        ok_shadow = {"offset_x_px": 3, "offset_y_px": 3, "blur_px": 2}
        integer_x = "O campo layers[].shadow.offset_x_px deve ser um inteiro entre -100 e 100."
        integer_y = "O campo layers[].shadow.offset_y_px deve ser um inteiro entre -100 e 100."
        integer_blur = "O campo layers[].shadow.blur_px deve ser um inteiro entre 0 e 50."
        integer_width = "O campo layers[].outline.width_px deve ser um inteiro entre 1 e 30."
        shadow_color = "O campo layers[].shadow.color deve estar no formato hexadecimal #RRGGBB."
        outline_color = "O campo layers[].outline.color deve estar no formato hexadecimal #RRGGBB."
        opacity_range = "O campo layers[].shadow.opacity deve estar entre 0 e 1."
        not_object = "deve ser um objeto JSON."
        cases: list[tuple[str, dict[str, Any], str]] = [
            # (nome, campos extras da camada de texto, trecho esperado da mensagem)
            ("shadow: campo desconhecido", {"shadow": {**ok_shadow, "spread_px": 2}}, "campo não permitido em layers[].shadow"),
            ("shadow: objeto vazio", {"shadow": {}}, "O campo layers[].shadow.blur_px é obrigatório."),
            ("shadow: sem offset_x_px", {"shadow": {"offset_y_px": 1, "blur_px": 1}}, "O campo layers[].shadow.offset_x_px é obrigatório."),
            ("shadow: sem offset_y_px", {"shadow": {"offset_x_px": 1, "blur_px": 1}}, "O campo layers[].shadow.offset_y_px é obrigatório."),
            ("shadow: sem blur_px", {"shadow": {"offset_x_px": 1, "offset_y_px": 1}}, "O campo layers[].shadow.blur_px é obrigatório."),
            ("shadow: nulo", {"shadow": None}, not_object),
            ("shadow: lista", {"shadow": [1, 1, 0]}, not_object),
            ("shadow: texto", {"shadow": "suave"}, not_object),
            ("shadow: booleano", {"shadow": True}, not_object),
            ("offset_x_px: texto", {"shadow": {**ok_shadow, "offset_x_px": "5"}}, integer_x),
            ("offset_x_px: decimal", {"shadow": {**ok_shadow, "offset_x_px": 5.5}}, integer_x),
            ("offset_x_px: decimal inteiro", {"shadow": {**ok_shadow, "offset_x_px": 5.0}}, integer_x),
            ("offset_x_px: booleano", {"shadow": {**ok_shadow, "offset_x_px": True}}, integer_x),
            ("offset_x_px: nulo", {"shadow": {**ok_shadow, "offset_x_px": None}}, integer_x),
            ("offset_x_px: acima de 100", {"shadow": {**ok_shadow, "offset_x_px": 101}}, integer_x),
            ("offset_x_px: abaixo de -100", {"shadow": {**ok_shadow, "offset_x_px": -101}}, integer_x),
            ("offset_y_px: booleano", {"shadow": {**ok_shadow, "offset_y_px": False}}, integer_y),
            ("offset_y_px: acima de 100", {"shadow": {**ok_shadow, "offset_y_px": 1_000}}, integer_y),
            ("offset_y_px: abaixo de -100", {"shadow": {**ok_shadow, "offset_y_px": -100.5}}, integer_y),
            ("blur_px: negativo", {"shadow": {**ok_shadow, "blur_px": -1}}, integer_blur),
            ("blur_px: acima de 50", {"shadow": {**ok_shadow, "blur_px": 51}}, integer_blur),
            ("blur_px: decimal", {"shadow": {**ok_shadow, "blur_px": 1.5}}, integer_blur),
            ("blur_px: booleano", {"shadow": {**ok_shadow, "blur_px": True}}, integer_blur),
            ("shadow.color: nome", {"shadow": {**ok_shadow, "color": "black"}}, shadow_color),
            ("shadow.color: curta", {"shadow": {**ok_shadow, "color": "#12345"}}, shadow_color),
            ("shadow.color: sem #", {"shadow": {**ok_shadow, "color": "112233"}}, shadow_color),
            ("shadow.color: não hexadecimal", {"shadow": {**ok_shadow, "color": "#GGGGGG"}}, shadow_color),
            ("shadow.color: quebra de linha final", {"shadow": {**ok_shadow, "color": "#112233\n"}}, shadow_color),
            ("shadow.color: injeção de filtro", {"shadow": {**ok_shadow, "color": "#000000,drawtext"}}, shadow_color),
            ("shadow.color: número", {"shadow": {**ok_shadow, "color": 123456}}, shadow_color),
            ("shadow.color: nulo", {"shadow": {**ok_shadow, "color": None}}, shadow_color),
            ("opacity: acima de 1", {"shadow": {**ok_shadow, "opacity": 1.01}}, opacity_range),
            ("opacity: negativa", {"shadow": {**ok_shadow, "opacity": -0.01}}, opacity_range),
            ("opacity: booleana", {"shadow": {**ok_shadow, "opacity": True}}, "deve ser um número finito."),
            ("opacity: texto", {"shadow": {**ok_shadow, "opacity": "0.5"}}, "deve ser um número finito."),
            ("opacity: nula", {"shadow": {**ok_shadow, "opacity": None}}, "deve ser um número finito."),
            ("outline: campo desconhecido", {"outline": {"width_px": 2, "style": "dashed"}}, "campo não permitido em layers[].outline"),
            ("outline: objeto vazio", {"outline": {}}, "O campo layers[].outline.width_px é obrigatório."),
            ("outline: só cor", {"outline": {"color": "#FF0000"}}, "O campo layers[].outline.width_px é obrigatório."),
            ("outline: nulo", {"outline": None}, not_object),
            ("outline: lista", {"outline": [2]}, not_object),
            ("outline: número", {"outline": 2}, not_object),
            ("width_px: zero", {"outline": {"width_px": 0}}, integer_width),
            ("width_px: negativo", {"outline": {"width_px": -2}}, integer_width),
            ("width_px: acima de 30", {"outline": {"width_px": 31}}, integer_width),
            ("width_px: decimal", {"outline": {"width_px": 2.5}}, integer_width),
            ("width_px: texto", {"outline": {"width_px": "2"}}, integer_width),
            ("width_px: booleano", {"outline": {"width_px": True}}, integer_width),
            ("width_px: nulo", {"outline": {"width_px": None}}, integer_width),
            ("outline.color: inválida", {"outline": {"width_px": 2, "color": "vermelho"}}, outline_color),
            ("outline.color: nula", {"outline": {"width_px": 2, "color": None}}, outline_color),
            # A sombra válida não mascara um contorno inválido na mesma camada.
            ("outline inválido com shadow válido", {"shadow": ok_shadow, "outline": {"width_px": 0}}, integer_width),
        ]
        for name, extra, expected in cases:
            with self.subTest(case=name):
                workdir = self.new_workdir(plan_with_layers([text_layer(**extra)]))  # nenhuma fonte em disco
                with patch("editor.plan.validation.media.inspect_source") as inspect:
                    with self.assertRaises(CliError) as raised:
                        validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertIn(expected, raised.exception.message)
                inspect.assert_not_called()

    def test_error_messages_never_echo_the_rejected_value(self) -> None:
        """A mensagem nomeia o campo e a regra, mas não devolve o valor recebido (que pode ser texto livre)."""

        sentinel = "VALOR-RECUSADO-123"
        for extra in (
            {"shadow": {"offset_x_px": sentinel, "offset_y_px": 1, "blur_px": 1}},
            {"shadow": {"offset_x_px": 1, "offset_y_px": 1, "blur_px": 1, "color": sentinel}},
            {"shadow": {"offset_x_px": 1, "offset_y_px": 1, "blur_px": 1, "opacity": sentinel}},
            {"shadow": {"offset_x_px": 1, "offset_y_px": 1, "blur_px": 1, sentinel: 1}},
            {"outline": {"width_px": sentinel}},
            {"outline": {"width_px": 1, "color": sentinel}},
            {"outline": {"width_px": 1, sentinel: 1}},
        ):
            with self.subTest(extra=sorted(extra)):
                workdir = self.new_workdir(plan_with_layers([text_layer(**extra)]))
                with self.assertRaises(CliError) as raised:
                    validate_plan(workdir)
                self.assertEqual(raised.exception.code, "PLAN_INVALID")
                self.assertNotIn(sentinel, raised.exception.message)

    def test_style_is_refused_on_image_and_video_layers_before_probing_media(self) -> None:
        """`shadow` e `outline` só existem em camada `text`: em `image` e `video` são campos não permitidos."""

        box = {"start_s": 0.2, "end_s": 1.3, "x": 0.1, "y": 0.1, "width": 0.3, "height": 0.3}
        layers = {
            "image": {"type": "image", "source_id": "logo", "fit": "contain", **box},
            "video": {"type": "video", "source_id": "clip", "in_s": 0, "out_s": 1.1, "fit": "crop", **box},
        }
        styles = {
            "shadow": {"offset_x_px": 3, "offset_y_px": 3, "blur_px": 2},
            "outline": {"width_px": 2},
        }
        for layer_type, layer in layers.items():
            for field, value in styles.items():
                with self.subTest(layer=layer_type, field=field):
                    workdir = self.new_workdir(plan_with_layers([{**layer, field: value}]))
                    with patch("editor.plan.validation.media.inspect_source") as inspect:
                        with self.assertRaises(CliError) as raised:
                            validate_plan(workdir)
                    self.assertEqual(raised.exception.code, "PLAN_INVALID")
                    self.assertIn("O plano contém campo não permitido em layers[].", raised.exception.message)
                    inspect.assert_not_called()


def validate_plan_public(case: reframe_helpers.GridCase, plan: dict[str, Any]) -> dict[str, Any]:
    """Valida o plano com mídia simulada e devolve o envelope público (sem as chaves privadas)."""

    workdir = case.fake_media_workdir(plan)
    with patch("editor.plan.validation.media.inspect_source", side_effect=reframe_helpers.fake_inspect_by_name):
        return validate_plan(workdir)


# --- 2. Grafo --------------------------------------------------------------------------------------


class TextStyleGraphTests(unittest.TestCase):
    """O grafo é o de antes sem estilo e, com estilo, tem as ramificações e os valores escalados esperados."""

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFprobe local (o plano do fixture é validado de verdade) e o fixture do workflow."""

        require_tools("ffprobe")
        require_fixtures(WORKFLOW_PLAN)

    def graph(self, **style: dict[str, Any]) -> tuple[str, str]:
        """Grafos da full (1280x720) e da preview (704x396) do plano do workflow com o estilo na camada de texto."""

        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
            plan["layers"][0].update(style)
            (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
            document, validation = load_validated_plan(workdir)
            full = build_ffmpeg_graph(
                document, with_full_width(validation, 1_280), canvas_width=1_280, canvas_height=720
            )
            preview = build_ffmpeg_graph(
                document, with_full_width(validation, 1_280), canvas_width=704, canvas_height=396
            )
        return full.filter_complex, preview.filter_complex

    def test_without_style_the_full_graph_is_the_recorded_one(self) -> None:
        """Compatibilidade: sem `shadow` e `outline` o `filter_complex` da full tem o hash anterior ao estilo."""

        full, _ = self.graph()

        # Sem o timestamp refeito no posicionamento do áudio da 2.16.1 (`without_position_retiming`) e sem a grade de quadros
        # do plano da 2.25.0 (`without_frame_grid`).
        self.assertEqual(
            hashlib.sha256(without_position_retiming(without_frame_grid(full)).encode("utf-8")).hexdigest(),
            GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_1280,
        )
        self.assertNotIn("borderw", full)
        self.assertNotIn("gblur", full)
        self.assertNotIn("textshadow", full)

    def test_outline_only_adds_the_drawtext_border_and_keeps_one_surface(self) -> None:
        """O contorno é `borderw`/`bordercolor` do próprio `drawtext`, sem superfície nem desfoque extras."""

        plain, _ = self.graph()
        full, preview = self.graph(outline={"width_px": 6, "color": "#FF0000"})

        self.assertIn("fontcolor=#FFFFFF:borderw=6:bordercolor=#FF0000:text=", full)
        self.assertEqual(full.count("drawtext="), 1)
        self.assertNotIn("gblur", full)
        self.assertNotIn("textshadow", full)
        # A preview usa a largura escalada: 6 x 704 / 1280 = 3,3.
        self.assertIn("borderw=3:bordercolor=#FF0000", preview)
        # Só a superfície do texto muda: o resto do grafo (da composição em diante) é o mesmo.
        self.assertEqual(
            full.split("[textlayer0];")[1], plain.split("[textlayer0];")[1],
            "a composição da camada sobre o vídeo deve continuar igual",
        )

    def test_shadow_is_a_blurred_offset_copy_composed_behind_the_text(self) -> None:
        """A sombra é uma superfície na cor dela, deslocada, desfocada e com alfa, sob o texto nítido."""

        full, _ = self.graph(shadow={
            "offset_x_px": 20, "offset_y_px": -8, "blur_px": 10, "color": "#112233", "opacity": 0.4,
        })

        parts = full.split(";")
        shadow_surface = next(part for part in parts if part.endswith("[textshadow0]"))
        face_surface = next(part for part in parts if part.endswith("[textface0]"))
        behind = next(part for part in parts if part.endswith("[textlayer0]"))
        # Superfície da sombra: nasce na cor da sombra (alfa 0), texto opaco deslocado, `gblur` com
        # sigma = blur / 2 e o alfa multiplicado pela opacidade uma única vez, depois do desfoque.
        self.assertTrue(shadow_surface.startswith("color=c=#112233@0:"), shadow_surface)
        self.assertIn("fontcolor=#112233:text=", shadow_surface)
        # O texto recua da borda da caixa pelo alcance dos efeitos (`_text_effects_reach`): deslocamento 20 mais
        # 3 sigmas do desfoque (3 x 5 = 15) = 35; a sombra soma o deslocamento dela a essa posição.
        self.assertIn("x=w-text_w-35+20:y=35-8", shadow_surface)
        self.assertIn(f"gblur=sigma={10 * SHADOW_SIGMA_PER_BLUR_PX:g}", shadow_surface)
        self.assertEqual(SHADOW_SIGMA_PER_BLUR_PX, 0.5)
        self.assertTrue(shadow_surface.endswith("colorchannelmixer=aa=0.4[textshadow0]"), shadow_surface)
        self.assertLess(shadow_surface.index("gblur"), shadow_surface.index("colorchannelmixer"))
        # A superfície é um quadro só (`trim=end_frame=1` logo depois da fonte `color`), então o
        # `gblur`, o passo caro, roda uma única vez em vez de a cada quadro.
        self.assertIn(":r=25,trim=end_frame=1,format=rgba,drawtext=", shadow_surface)
        self.assertEqual(shadow_surface.count("trim="), 1)
        # Texto nítido: posição recuada, sem o deslocamento da sombra, e na cor do plano.
        self.assertTrue(face_surface.startswith("color=c=black@0:"), face_surface)
        self.assertIn("fontcolor=#FFFFFF:text=", face_surface)
        self.assertTrue(face_surface.endswith("x=w-text_w-35:y=35[textface0]"), face_surface)
        # Composição: sombra atrás (primeira entrada), texto na frente, e o rótulo de saída é o de sempre.
        # O quadro composto é repetido só no intervalo visível, a partir do quadro da grade de 25 fps
        # que contém o início da camada (0,5 s no fixture).
        self.assertTrue(behind.startswith("[textshadow0][textface0]overlay=format=auto,loop=loop=-1:size=1:start=0,"), behind)
        self.assertTrue(behind.endswith("setpts=PTS-STARTPTS+floor(0.5/TB)[textlayer0]"), behind)
        self.assertIn("[vconcat][textlayer0]overlay=x=", full)
        self.assertIn("[vtext0]", full)

    def test_sharp_shadow_has_no_blur_and_the_shadow_copy_carries_the_outline(self) -> None:
        """Com `blur_px` 0 não há `gblur`; com contorno a cópia da sombra o repete na cor da sombra."""

        full, _ = self.graph(
            shadow={"offset_x_px": 5, "offset_y_px": 5, "blur_px": 0, "color": "#000000"},
            outline={"width_px": 4, "color": "#FF0000"},
        )

        self.assertNotIn("gblur", full)
        self.assertEqual(full.count("drawtext="), 2)
        self.assertIn("fontcolor=#000000:borderw=4:bordercolor=#000000:text=", full)  # cópia da sombra
        self.assertIn("fontcolor=#FFFFFF:borderw=4:bordercolor=#FF0000:text=", full)  # texto nítido

    def test_preview_scales_every_pixel_value_like_the_font_size(self) -> None:
        """Na preview deslocamentos, desfoque e contorno saem escalados pela razão das larguras (704/1280)."""

        style = {
            "shadow": {"offset_x_px": 20, "offset_y_px": -20, "blur_px": 20, "opacity": 0.5},
            "outline": {"width_px": 20},
        }
        full, preview = self.graph(**style)

        # Full: valores declarados. Preview: 20 x 704 / 1280 = 11 em todos (sinal preservado). O recuo da borda é o
        # alcance dos efeitos na mesma escala: contorno + deslocamento + 3 sigmas = 20 + 20 + 30 = 70 na full e
        # 11 + 11 + ceil(3 x 5,5) = 39 na preview.
        self.assertIn("x=w-text_w-70+20:y=70-20", full)
        self.assertIn(f"gblur=sigma={20 * SHADOW_SIGMA_PER_BLUR_PX:g},", full)
        self.assertIn("borderw=20", full)
        self.assertIn("x=w-text_w-39+11:y=39-11", preview)
        self.assertIn(f"gblur=sigma={11 * SHADOW_SIGMA_PER_BLUR_PX:g},", preview)
        self.assertIn("borderw=11", preview)
        self.assertNotIn("borderw=20", preview)

    def test_scaled_style_pixels_keeps_sign_zero_and_minimum_one(self) -> None:
        """Regra da decisão 18: arredondado como o `size_px`, mínimo 1 em magnitude, sinal e zero preservados."""

        self.assertEqual(_scaled_style_pixels(20, 704, 1_280), 11)  # 11,0
        self.assertEqual(_scaled_style_pixels(-20, 704, 1_280), -11)
        self.assertEqual(_scaled_style_pixels(20, 404, 1_080), 7)  # 7,48
        self.assertEqual(_scaled_style_pixels(5, 1, 2), 3)  # 2,5 arredonda para cima
        self.assertEqual(_scaled_style_pixels(-5, 1, 2), -3)  # simétrico, afastando do zero
        self.assertEqual(_scaled_style_pixels(1, 404, 1_080), 1)  # 0,37 sobe ao mínimo
        self.assertEqual(_scaled_style_pixels(-1, 404, 1_080), -1)
        self.assertEqual(_scaled_style_pixels(0, 404, 1_080), 0)
        self.assertEqual(_scaled_style_pixels(0, 1_280, 1_280), 0)
        # Na full (fator 1) todo valor válido passa sem alteração, inclusive negativos e o zero.
        for value in range(-plan_schema.SHADOW_OFFSET_MAX, plan_schema.SHADOW_OFFSET_MAX + 1):
            self.assertEqual(_scaled_style_pixels(value, 1_080, 1_080), value)
            self.assertEqual(_scaled_style_pixels(value, 1_280, 1_280), value)


# --- 3. Render real: preview e full, 16:9 e 9:16 ---------------------------------------------------

BACKGROUND_LUMA = 224
"""Luma do fundo (cinza claro 0xE0E0E0): claro o bastante para a sombra e o contorno se destacarem."""

DARK_LUMA = 150
"""Abaixo disto o pixel é contorno ou sombra (vermelho ~76, sombra preta a 50% ~112, preta ~0)."""

WHITE_GREEN = 244
"""Canal verde acima disto é a haste branca do texto (o fundo tem 224 e o vermelho tem 0)."""

MIN_STEM_PIXELS = 5
"""Pixels brancos mínimos para uma linha ou coluna contar como haste (a haste mais fina mede 10 px)."""

STRIP_TOLERANCE_PX = 2
"""Tolerância da largura de uma faixa: um pixel de anti-aliasing por borda e o croma 4:2:0 do x264."""

FRACTION_TOLERANCE = 0.02
"""Tolerância da spec (A12): 2% da largura do quadro entre a razão da preview e a da full."""

SAMPLE_SECONDS = 0.7
"""Instante com os letreiros visíveis (as camadas vão de 0,2 s a 1,3 s)."""

LAYER_BOX_WIDTH = 0.15
LAYER_BOX_STEP = 0.16
"""Cada cenário é um letreiro "I" numa caixa de 15% da largura do quadro, em colunas de passo 16%."""

LAYER_Y = 0.3
LAYER_HEIGHT = 0.5
SIZE_PX = 240

SCENARIOS: dict[str, dict[str, Any]] = {
    "outline": {"outline": {"width_px": 20, "color": "#FF0000"}},
    "shadow": {"shadow": {"offset_x_px": 20, "offset_y_px": 16, "blur_px": 0}},
    "shadow_opacity_zero": {"shadow": {"offset_x_px": 20, "offset_y_px": 16, "blur_px": 0, "opacity": 0}},
    "shadow_blur": {"shadow": {"offset_x_px": 12, "offset_y_px": 0, "blur_px": 20}},
    "shadow_red_left": {
        "shadow": {"offset_x_px": -20, "offset_y_px": 16, "blur_px": 0, "color": "#FF0000", "opacity": 1}
    },
    "shadow_with_outline": {
        "shadow": {"offset_x_px": 20, "offset_y_px": 0, "blur_px": 0, "color": "#000000", "opacity": 1},
        "outline": {"width_px": 8, "color": "#000000"},
    },
}
"""Estilo de cada letreiro; a ordem define a coluna. Valores em pixels da largura da full."""

ASPECT_CASES = {
    # proporção: (fit da fonte, canvas da preview, canvas da full)
    "16:9": ("preserve", (704, 396), (1_280, 720)),
    "9:16": ("crop", (404, 720), (1_080, 1_920)),
}


def create_light_source(path: Path, frame_rate: int = 25) -> None:
    """Gera a fonte 1280x720 cinza claro, sem áudio, para que só o texto estilizado apareça no quadro."""

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0xE0E0E0:s=1280x720:r={frame_rate}:d=1.5",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def style_render_plan(aspect_ratio: str, fit: str) -> dict[str, Any]:
    """Plano de um segmento mudo com um letreiro "I" estilizado por cenário, lado a lado."""

    layers = []
    for index, style in enumerate(SCENARIOS.values()):
        layers.append({
            "type": "text", "start_s": 0.2, "end_s": 1.3,
            "x": round(0.02 + index * LAYER_BOX_STEP, 2), "y": LAYER_Y,
            "width": LAYER_BOX_WIDTH, "height": LAYER_HEIGHT,
            "text": "I", "font": "Arial Bold", "size_px": SIZE_PX,
            "color": "#FFFFFF", "align": "center", "wrap": False, **copy.deepcopy(style),
        })
    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": aspect_ratio},
        "sources": [{"id": "light", "kind": "video", "path": "sources/light.mp4"}],
        "segments": [{
            "video": {"source_id": "light", "in_s": 0, "out_s": 1.5, "fit": fit},
            "audio": {"mode": "mute", "tracks": []},
        }],
        "cuts": [],
        "layers": layers,
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def read_rgb_frame(path: Path, width: int, height: int, frame_index: int | None = None) -> bytes:
    """Decodifica um quadro RGB de 8 bits do vídeo: o de índice `frame_index` ou o do instante `SAMPLE_SECONDS`."""

    seek = ["-vf", f"select=eq(n\,{frame_index})"] if frame_index is not None else []
    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            *([] if frame_index is not None else ["-ss", str(SAMPLE_SECONDS)]),
            "-i", str(path), *seek, "-frames:v", "1", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        check=True,
    )
    if len(result.stdout) != width * height * 3:
        raise AssertionError(f"quadro de {path.name} com tamanho inesperado")
    return result.stdout


class Frame:
    """Quadro RGB bruto com leitura de luma por pixel e medição das faixas ao redor da haste do "I"."""

    def __init__(self, data: bytes, width: int, height: int) -> None:
        """Guarda os bytes RGB (3 por pixel, linha a linha) e as dimensões do quadro."""

        self.data = data
        self.width = width
        self.height = height

    def rgb(self, x: int, y: int) -> tuple[int, int, int]:
        """Cor (R, G, B) do pixel (x, y)."""

        offset = (y * self.width + x) * 3
        return self.data[offset], self.data[offset + 1], self.data[offset + 2]

    def luma(self, x: int, y: int) -> int:
        """Luma BT.601 do pixel (x, y), de 0 a 255."""

        red, green, blue = self.rgb(x, y)
        return (299 * red + 587 * green + 114 * blue) // 1000

    def box(self, index: int) -> tuple[int, int, int, int]:
        """Caixa em pixels `(esquerda, direita, topo, base)` do letreiro do cenário `index` neste quadro.

        Mesma regra de arredondamento da caixa da camada (início truncado, fim arredondado para cima),
        escrita aqui de forma independente do grafo.
        """

        x = round(0.02 + index * LAYER_BOX_STEP, 2)
        return (
            int(x * self.width),
            min(self.width, math.ceil((x + LAYER_BOX_WIDTH) * self.width)),
            int(LAYER_Y * self.height),
            min(self.height, math.ceil((LAYER_Y + LAYER_HEIGHT) * self.height)),
        )

    def stem(self, index: int) -> tuple[int, int, int, int]:
        """Retângulo `(esquerda, direita, topo, base)` dos pixels brancos da haste dentro da caixa do cenário.

        `direita` e `base` são exclusivos. Falha se não houver haste, o que denuncia texto ausente.
        Colunas e linhas só contam com `MIN_STEM_PIXELS` pixels brancos: o x264 deixa pixels soltos
        de croma esverdeado nos cantos do contorno vermelho, que não fazem parte da haste.
        """

        left, right, top, bottom = self.box(index)
        columns = [0] * (right - left)
        rows = [0] * (bottom - top)
        for y in range(top, bottom):
            for x in range(left, right):
                if self.data[(y * self.width + x) * 3 + 1] > WHITE_GREEN:
                    columns[x - left] += 1
                    rows[y - top] += 1
        stem_columns = [left + offset for offset, count in enumerate(columns) if count >= MIN_STEM_PIXELS]
        stem_rows = [top + offset for offset, count in enumerate(rows) if count >= MIN_STEM_PIXELS]
        if not stem_columns or not stem_rows:
            raise AssertionError(f"nenhuma haste branca na caixa do cenário {index}")
        return min(stem_columns), max(stem_columns) + 1, min(stem_rows), max(stem_rows) + 1

    def dark_in_row(self, index: int, y: int, start: int, stop: int) -> list[int]:
        """Posições x escuras (luma abaixo de `DARK_LUMA`) da linha `y` entre `start` e `stop` (exclusivo).

        A janela é recortada pela caixa do cenário `index`, para a medição nunca ler o letreiro vizinho.
        """

        left, right, _, _ = self.box(index)
        return [x for x in range(max(left, start), min(right, stop)) if self.luma(x, y) < DARK_LUMA]

    def dark_in_column(self, index: int, x: int, start: int, stop: int) -> list[int]:
        """Posições y escuras da coluna `x` entre `start` e `stop` (exclusivo), recortadas pela caixa do cenário."""

        _, _, top, bottom = self.box(index)
        return [y for y in range(max(top, start), min(bottom, stop)) if self.luma(x, y) < DARK_LUMA]


def overlap_column(left: int, right: int, dx: int) -> int:
    """Coluna x dentro da haste `[left, right)` e da sombra dela deslocada `dx` px, onde se mede a faixa de baixo.

    A sombra desloca a haste inteira; só no cruzamento dos dois intervalos há sombra logo abaixo da haste.
    """

    first, last = max(left, left + dx), min(right, right + dx)
    if last - first < 2:
        raise AssertionError("a haste é estreita demais para o deslocamento medido")
    return (first + last) // 2


def round_half_up(value: float) -> int:
    """Arredonda meio para cima, a regra da spec (decisão 11), sem depender do código sob teste."""

    return int(math.floor(value + 0.5))


class TextStyleRenderTests(unittest.TestCase):
    """A12: contorno e sombra medidos em pixels de quadros reais da preview e da full, em 16:9 e 9:16."""

    @classmethod
    def setUpClass(cls) -> None:
        """Renderiza uma vez, por proporção, a preview e a full do plano com os seis cenários."""

        require_tools("ffmpeg", "ffprobe")
        cls.root = PROJECT_ROOT / f"tmp-text-style-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)
        cls.frames: dict[str, dict[str, Frame]] = {}
        for aspect_ratio, (fit, preview_size, full_size) in ASPECT_CASES.items():
            workdir = cls.root / aspect_ratio.replace(":", "x")
            (workdir / "sources").mkdir(parents=True)
            create_light_source(workdir / "sources" / "light.mp4")
            (workdir / "plan.json").write_text(
                json.dumps(style_render_plan(aspect_ratio, fit)), encoding="utf-8"
            )
            preview = render_preview(workdir)
            approve_workdir(workdir)
            full = render_full(workdir)
            if (preview["video"]["width"], preview["video"]["height"]) != preview_size:
                raise AssertionError(f"preview {aspect_ratio} com tamanho inesperado")
            if (full["video"]["width"], full["video"]["height"]) != full_size:
                raise AssertionError(f"full {aspect_ratio} com tamanho inesperado")
            cls.frames[aspect_ratio] = {
                "preview": Frame(read_rgb_frame(workdir / "preview.mp4", *preview_size), *preview_size),
                "full": Frame(read_rgb_frame(workdir / "full.mp4", *full_size), *full_size),
            }

    def expected_pixels(self, declared: int, kind: str, aspect_ratio: str) -> int:
        """Valor esperado em pixels: o declarado na full e, na preview, o escalado pela razão das larguras."""

        _, preview_size, full_size = ASPECT_CASES[aspect_ratio]
        if kind == "full":
            return declared
        return max(1, round_half_up(declared * preview_size[0] / full_size[0]))

    def each_frame(self, aspect_ratio: str) -> list[tuple[str, Frame]]:
        """Pares `(preview|full, quadro)` da proporção, na ordem em que as asserções os percorrem."""

        return [(kind, self.frames[aspect_ratio][kind]) for kind in ("preview", "full")]

    def assert_same_fraction(self, aspect_ratio: str, measured: dict[str, float]) -> None:
        """Preview e full têm a mesma fração da largura do quadro, dentro dos 2% da spec."""

        if set(measured) != {"preview", "full"}:
            return  # uma medição já falhou no subTest dela; a razão não tem o que comparar
        _, preview_size, full_size = ASPECT_CASES[aspect_ratio]
        self.assertAlmostEqual(
            measured["preview"] / preview_size[0], measured["full"] / full_size[0], delta=FRACTION_TOLERANCE
        )

    def test_outline_has_the_declared_color_and_thickness_around_the_letter(self) -> None:
        """Contorno vermelho de 20 px (full): faixa da largura esperada nos três lados e nenhum pixel além dela."""

        index = list(SCENARIOS).index("outline")
        declared = SCENARIOS["outline"]["outline"]["width_px"]
        for aspect_ratio in ASPECT_CASES:
            measured: dict[str, float] = {}
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    width = self.expected_pixels(declared, kind, aspect_ratio)
                    left, right, top, bottom = frame.stem(index)
                    middle_row = (top + bottom) // 2
                    middle_column = (left + right) // 2  # sem deslocamento: o contorno cerca a haste inteira
                    sides = {
                        "esquerda": frame.dark_in_row(index, middle_row, left - width - 12, left),
                        "direita": frame.dark_in_row(index, middle_row, right, right + width + 12),
                        "baixo": frame.dark_in_column(index, middle_column, bottom, bottom + width + 12),
                    }
                    for side, dark in sides.items():
                        self.assertAlmostEqual(len(dark), width, delta=STRIP_TOLERANCE_PX, msg=side)
                    # Nenhum pixel de contorno além da espessura (com folga de 3 px de borda).
                    self.assertEqual(frame.dark_in_row(index, middle_row, left - width - 12, left - width - 3), [])
                    self.assertEqual(frame.dark_in_row(index, middle_row, right + width + 3, right + width + 12), [])
                    self.assertEqual(frame.dark_in_column(index, middle_column, bottom + width + 3, bottom + width + 12), [])
                    # Cor do contorno: vermelho no meio da faixa esquerda.
                    red, green, blue = frame.rgb(left - width // 2 - 1, middle_row)
                    self.assertTrue(red > 170 and green < 110 and blue < 110, (red, green, blue))
                    measured[kind] = float(len(sides["direita"]))
            self.assert_same_fraction(aspect_ratio, measured)

    def test_shadow_is_offset_down_and_right_with_the_declared_opacity(self) -> None:
        """Sombra preta a 50% deslocada (20, 16): faixa à direita e embaixo, nada à esquerda, cinza ~112."""

        index = list(SCENARIOS).index("shadow")
        shadow = SCENARIOS["shadow"]["shadow"]
        for aspect_ratio in ASPECT_CASES:
            horizontal: dict[str, float] = {}
            vertical: dict[str, float] = {}
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    dx = self.expected_pixels(shadow["offset_x_px"], kind, aspect_ratio)
                    dy = self.expected_pixels(shadow["offset_y_px"], kind, aspect_ratio)
                    left, right, top, bottom = frame.stem(index)
                    middle_row = (top + bottom) // 2
                    middle_column = overlap_column(left, right, dx)
                    right_strip = frame.dark_in_row(index, middle_row, right, right + dx + 12)
                    bottom_strip = frame.dark_in_column(index, middle_column, bottom, bottom + dy + 12)
                    self.assertAlmostEqual(len(right_strip), dx, delta=STRIP_TOLERANCE_PX)
                    self.assertAlmostEqual(len(bottom_strip), dy, delta=STRIP_TOLERANCE_PX)
                    # O lado oposto (esquerda) não tem sombra.
                    self.assertEqual(frame.dark_in_row(index, middle_row, left - dx - 12, left), [])
                    # Opacidade 0.5 de preto sobre o fundo de luma 224 dá ~112 (tolerância de 14 níveis
                    # pela quantização do x264 e pelo alfa de 8 bits, 127,5).
                    levels = sorted(frame.luma(x, middle_row) for x in right_strip)
                    self.assertAlmostEqual(levels[len(levels) // 2], BACKGROUND_LUMA * 0.5, delta=14)
                    horizontal[kind] = float(len(right_strip))
                    vertical[kind] = float(len(bottom_strip))
            self.assert_same_fraction(aspect_ratio, horizontal)
            self.assert_same_fraction(aspect_ratio, vertical)

    def test_shadow_disappears_with_opacity_zero(self) -> None:
        """Com `opacity` 0 não sobra pixel de sombra em lado nenhum da haste."""

        index = list(SCENARIOS).index("shadow_opacity_zero")
        shadow = SCENARIOS["shadow_opacity_zero"]["shadow"]
        for aspect_ratio in ASPECT_CASES:
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    dx = self.expected_pixels(shadow["offset_x_px"], kind, aspect_ratio)
                    dy = self.expected_pixels(shadow["offset_y_px"], kind, aspect_ratio)
                    left, right, top, bottom = frame.stem(index)
                    middle_row = (top + bottom) // 2
                    middle_column = overlap_column(left, right, dx)
                    self.assertEqual(frame.dark_in_row(index, middle_row, left - dx - 12, left), [])
                    self.assertEqual(frame.dark_in_row(index, middle_row, right, right + dx + 12), [])
                    self.assertEqual(frame.dark_in_column(index, middle_column, bottom, bottom + dy + 12), [])
                    around = [frame.luma(x, middle_row) for x in range(right + 2, right + dx + 10)]
                    self.assertGreaterEqual(min(around), BACKGROUND_LUMA - 8)

    def test_blur_spreads_the_shadow_into_a_gradient(self) -> None:
        """`blur_px` > 0 troca a borda dura por um gradiente medido em pixels, na mesma fração em preview e full."""

        sharp_index = list(SCENARIOS).index("shadow")
        blur_index = list(SCENARIOS).index("shadow_blur")
        # Preto a 50% dá luma ~112 no centro de uma sombra nítida. Pixel de gradiente é o que fica
        # entre o patamar (112 + 8) e o fundo (224 - 12), com margem para a quantização do x264.
        low, high = BACKGROUND_LUMA * 0.5 + 8, BACKGROUND_LUMA - 12

        def transition(frame: Frame, index: int, span: int) -> int:
            """Pixels à direita da haste com luma entre o patamar da sombra e o fundo (o gradiente)."""

            _, right, top, bottom = frame.stem(index)
            middle_row = (top + bottom) // 2
            box_right = frame.box(index)[1]
            return sum(
                1 for x in range(right, min(right + span, box_right)) if low < frame.luma(x, middle_row) < high
            )

        for aspect_ratio in ASPECT_CASES:
            measured: dict[str, float] = {}
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    blur = self.expected_pixels(SCENARIOS["shadow_blur"]["shadow"]["blur_px"], kind, aspect_ratio)
                    span = 6 * blur  # bem além da cauda do gradiente, ainda dentro da caixa do letreiro
                    sharp = transition(frame, sharp_index, span)
                    blurred = transition(frame, blur_index, span)
                    self.assertLessEqual(sharp, 3, "a sombra nítida só tem o pixel de anti-aliasing da borda")
                    # O gradiente de um desfoque gaussiano de sigma = blur/2 ocupa bem mais que `blur`
                    # pixels (medido: 1,3 a 1,6 vezes); exige-se 75% disso e ao menos 3 pixels além da borda.
                    self.assertGreaterEqual(blurred, 0.75 * blur)
                    self.assertGreaterEqual(blurred, sharp + 3)
                    measured[kind] = float(blurred)
            self.assert_same_fraction(aspect_ratio, measured)

    def test_shadow_color_and_negative_offset_move_the_shadow_left(self) -> None:
        """Sombra vermelha opaca com `offset_x_px` -20: faixa vermelha à esquerda e embaixo, nada à direita."""

        index = list(SCENARIOS).index("shadow_red_left")
        shadow = SCENARIOS["shadow_red_left"]["shadow"]
        for aspect_ratio in ASPECT_CASES:
            measured: dict[str, float] = {}
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    dx = self.expected_pixels(abs(shadow["offset_x_px"]), kind, aspect_ratio)
                    dy = self.expected_pixels(shadow["offset_y_px"], kind, aspect_ratio)
                    left, right, top, bottom = frame.stem(index)
                    middle_row = (top + bottom) // 2
                    middle_column = overlap_column(left, right, -dx)
                    left_strip = frame.dark_in_row(index, middle_row, left - dx - 12, left)
                    self.assertAlmostEqual(len(left_strip), dx, delta=STRIP_TOLERANCE_PX)
                    self.assertEqual(frame.dark_in_row(index, middle_row, right, right + dx + 12), [])
                    bottom_strip = frame.dark_in_column(index, middle_column, bottom, bottom + dy + 12)
                    self.assertAlmostEqual(len(bottom_strip), dy, delta=STRIP_TOLERANCE_PX)
                    red, green, blue = frame.rgb(left - dx // 2 - 1, middle_row)
                    self.assertTrue(red > 170 and green < 110 and blue < 110, (red, green, blue))
                    measured[kind] = float(len(left_strip))
            self.assert_same_fraction(aspect_ratio, measured)

    def test_first_visible_frame_has_text_and_shadow_when_start_is_off_the_25fps_grid(self) -> None:
        """Fonte de 60 fps e `start_s` 0,53 (fora da grade de 25 fps): o primeiro quadro da camada já tem texto e sombra.

        A superfície é gerada uma vez e repetida na grade de 25 fps a partir do quadro que
        contém `start_s` (0,52 s). Assim, o primeiro quadro visível da fonte a 60 fps
        (t = 0,5333 s, índice 32) já contém texto e sombra.
        """

        workdir = self.root / "off-grid"
        (workdir / "sources").mkdir(parents=True)
        create_light_source(workdir / "sources" / "light.mp4", frame_rate=60)
        plan = style_render_plan("16:9", "preserve")
        plan["layers"] = [{**plan["layers"][1], "start_s": 0.53, "x": 0.4, "width": 0.2}]  # cenário "shadow"
        (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        preview = render_preview(workdir)
        self.assertEqual(preview["video"]["frame_rate"], 60.0)

        width, height = ASPECT_CASES["16:9"][1]
        first = Frame(read_rgb_frame(workdir / "preview.mp4", width, height, frame_index=32), width, height)
        before = Frame(read_rgb_frame(workdir / "preview.mp4", width, height, frame_index=31), width, height)
        shadow = SCENARIOS["shadow"]["shadow"]
        dx = self.expected_pixels(shadow["offset_x_px"], "preview", "16:9")
        # A camada ocupa a faixa de 40% a 60% da largura; a caixa em pixels segue a regra do grafo.
        box = (int(0.4 * width), math.ceil(0.6 * width), int(LAYER_Y * height), math.ceil((LAYER_Y + LAYER_HEIGHT) * height))
        left, right, top, bottom = box
        middle_row = top + 40  # dentro da haste, que parte do topo da caixa e tem ~95 px de altura na preview
        # O quadro 31 (t = 0,5167 s) ainda não mostra a camada; o 32 (t = 0,5333 s) mostra a haste e a sombra.
        self.assertFalse(any(before.data[(middle_row * width + x) * 3 + 1] > WHITE_GREEN for x in range(left, right)))
        stem_pixels = [x for x in range(left, right) if first.data[(middle_row * width + x) * 3 + 1] > WHITE_GREEN]
        self.assertGreaterEqual(len(stem_pixels), MIN_STEM_PIXELS, "o primeiro quadro visível da camada está sem texto")
        shadow_pixels = [
            x for x in range(max(stem_pixels) + 1, right) if first.luma(x, middle_row) < DARK_LUMA
        ]
        self.assertAlmostEqual(len(shadow_pixels), dx, delta=STRIP_TOLERANCE_PX)

    def test_shadow_copy_includes_the_outline(self) -> None:
        """Sombra e contorno pretos e opacos: à direita a faixa escura soma o contorno e o deslocamento."""

        index = list(SCENARIOS).index("shadow_with_outline")
        style = SCENARIOS["shadow_with_outline"]
        for aspect_ratio in ASPECT_CASES:
            for kind, frame in self.each_frame(aspect_ratio):
                with self.subTest(aspect_ratio=aspect_ratio, frame=kind):
                    dx = self.expected_pixels(style["shadow"]["offset_x_px"], kind, aspect_ratio)
                    ring = self.expected_pixels(style["outline"]["width_px"], kind, aspect_ratio)
                    left, right, top, bottom = frame.stem(index)
                    middle_row = (top + bottom) // 2
                    strip = frame.dark_in_row(index, middle_row, right, right + ring + dx + 12)
                    # Contorno (ring) + deslocamento (dx): sem o contorno na cópia a faixa mediria só dx.
                    self.assertAlmostEqual(len(strip), ring + dx, delta=STRIP_TOLERANCE_PX + 1)
                    self.assertGreater(len(strip), dx + ring // 2)
                    # À esquerda só o contorno da letra (a sombra está à direita).
                    left_strip = frame.dark_in_row(index, middle_row, left - ring - 12, left)
                    self.assertAlmostEqual(len(left_strip), ring, delta=STRIP_TOLERANCE_PX)


# --- 4. Fim do texto no último quadro de saída antes de `end_s` (E8, A1 da phase 10) ---------------

HOLD_START_S = 1.01
"""Início das camadas de A1: fora da grade de 25 quadros por segundo (1,01 s é o quadro 25,25)."""

HOLD_LAYER_ENDS = (4.3083, 4.3747)
"""Fins das duas camadas de texto, onde a varredura do passo 1 da phase 10 falhava a 29,97 e a 30 fps
(o último quadro com texto vinha um antes do último dentro do intervalo)."""

HOLD_CAPTION_END_S = 4.3747
"""Fim da legenda queimada, na mesma fase da segunda camada."""

HOLD_LIT_GREEN = 200
HOLD_MIN_LIT_PIXELS = 30
"""Num fundo preto, a região tem texto quando passa de `HOLD_MIN_LIT_PIXELS` pixels com o verde acima de
`HOLD_LIT_GREEN` (o texto é branco; o corpo de uma letra tem centenas, o ringing do x264 não chega a isso)."""

HOLD_REGIONS = {
    # nome: (esquerda, direita, topo, base) como fração do quadro; as duas camadas ocupam a metade de cima
    # (lado a lado) e a legenda, a faixa de baixo (caixa padrão do 16:9: de 80% a 94% da altura).
    "camada A": (0.05, 0.45, 0.1, 0.4),
    "camada B": (0.55, 0.95, 0.1, 0.4),
    "legenda": (0.05, 0.95, 0.78, 0.96),
}
HOLD_ENDS = {"camada A": HOLD_LAYER_ENDS[0], "camada B": HOLD_LAYER_ENDS[1], "legenda": HOLD_CAPTION_END_S}
"""Fim de cada região de `HOLD_REGIONS`."""


def create_dark_source(path: Path, frame_rate: str) -> None:
    """Gera a fonte preta 640x360 com áudio, de 6 s, na taxa racional pedida (`25`, `30000/1001`, `30`).

    O fundo preto isola o texto branco; o áudio existe porque a legenda queimada é mapeada pelas faixas
    de áudio do segmento.
    """

    result = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=black:s=640x360:r={frame_rate}:d=6",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))


def hold_plan() -> dict[str, Any]:
    """Plano 16:9 de um segmento de 5,5 s com duas camadas de texto e uma legenda, todas com início em 1,01 s.

    As camadas ficam lado a lado na metade de cima e a legenda na caixa padrão de baixo, então uma só
    renderização mede os três fins. Todo texto é "MMMM" branco, de corpo grosso para a detecção.
    """

    layers = [
        {
            "type": "text", "start_s": HOLD_START_S, "end_s": end, "x": x, "y": 0.1, "width": 0.4, "height": 0.3,
            "text": "MMMM", "font": "Arial", "size_px": 50, "color": "#FFFFFF", "align": "center", "wrap": False,
        }
        for x, end in ((0.05, HOLD_LAYER_ENDS[0]), (0.55, HOLD_LAYER_ENDS[1]))
    ]
    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [{"id": "main", "kind": "video", "path": "sources/black.mp4"}],
        "segments": [{
            "video": {"source_id": "main", "in_s": 0, "out_s": 5.5, "fit": "preserve"},
            "audio": {"mode": "keep", "tracks": [{"source_id": "main", "in_s": 0, "out_s": 5.5, "gain_db": 0}]},
        }],
        "cuts": [],
        "layers": layers,
        "captions": {
            "style": {"font": "Arial", "size_px": 40, "color": "#FFFFFF"},
            "items": [{"source_id": "main", "in_s": HOLD_START_S, "out_s": HOLD_CAPTION_END_S, "text": "MMMM"}],
        },
        "audio_processing": {
            "normalize_loudness": False, "target_lufs": -16,
            "limiter": {"enabled": False, "ceiling_dbfs": -1}, "ducking": False,
        },
    }


def region_has_text(data: bytes, width: int, height: int, region: tuple[float, float, float, float]) -> bool:
    """Diz se a região (frações do quadro) de um quadro RGB bruto tem texto branco sobre o fundo preto."""

    left, right, top, bottom = region
    lit = 0
    for y in range(int(top * height), math.ceil(bottom * height)):
        row = data[(y * width + int(left * width)) * 3:(y * width + math.ceil(right * width)) * 3]
        lit += sum(1 for green in row[1::3] if green > HOLD_LIT_GREEN)
    return lit >= HOLD_MIN_LIT_PIXELS


def expected_text_frames(frame_rate: Fraction, start_s: float, end_s: float) -> tuple[int, int]:
    """Primeiro e último quadro de saída com texto: o primeiro com t >= início e o último com t < fim.

    O quadro `n` está em `n / frame_rate` s; a conta é exata (`Fraction`) e não usa o código sob teste.
    """

    first = math.ceil(Fraction(str(start_s)) * frame_rate)
    last = math.ceil(Fraction(str(end_s)) * frame_rate) - 1
    return first, last


class TextHoldEndTests(unittest.TestCase):
    """A1: o texto (camada e legenda) cobre o último quadro de saída com tempo menor que `end_s`.

    Renderiza preview e full de um plano real a 29,97, 30 e 25 quadros por segundo e confere, nos quadros
    em volta do primeiro e do último esperados, se a região do texto tem ou não texto. O primeiro quadro
    não pode mudar com a correção; os 29,97 e 30 fps reproduzem o defeito (último quadro um antes do
    esperado) e o 25 fps é a preservação (a saída está na grade de 25 da superfície, o caso já passava).
    """

    @classmethod
    def setUpClass(cls) -> None:
        """Garante FFmpeg e FFprobe e cria a pasta descartável dos três trabalhos."""

        require_tools("ffmpeg", "ffprobe")
        cls.root = PROJECT_ROOT / f"tmp-text-hold-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)

    def assert_text_ends_on_the_last_frame_before_end(self, name: str, frame_rate: str) -> None:
        """Renderiza o plano na taxa dada e confere o primeiro e o último quadro com texto em preview e full."""

        workdir = self.root / name
        (workdir / "sources").mkdir(parents=True)
        create_dark_source(workdir / "sources" / "black.mp4", frame_rate)
        (workdir / "plan.json").write_text(json.dumps(hold_plan()), encoding="utf-8")
        results = {"preview": render_preview(workdir)}
        approve_workdir(workdir)
        results["full"] = render_full(workdir)

        rate = Fraction(frame_rate)
        for kind, result in results.items():
            width, height = result["video"]["width"], result["video"]["height"]
            self.assertAlmostEqual(result["video"]["frame_rate"], float(rate), places=2)
            frames: dict[int, bytes] = {}

            def has_text(index: int, region: str) -> bool:
                """Lê o quadro `index` (uma vez por quadro) e diz se a região tem texto."""

                if index not in frames:
                    frames[index] = read_rgb_frame(workdir / f"{kind}.mp4", width, height, frame_index=index)
                return region_has_text(frames[index], width, height, HOLD_REGIONS[region])

            for region, end_s in HOLD_ENDS.items():
                first, last = expected_text_frames(rate, HOLD_START_S, end_s)
                # Primeiro quadro: já tem texto no esperado e ainda não tem no anterior (inalterado pela correção).
                # Último quadro: tem texto no esperado (o último com t < fim) e não tem no seguinte.
                for index, expected in ((first - 1, False), (first, True), (last, True), (last + 1, False)):
                    with self.subTest(frame=kind, region=region, quadro=index, taxa=frame_rate):
                        self.assertEqual(has_text(index, region), expected)

    def test_a1_text_and_caption_end_on_the_last_frame_before_end_at_29_97_fps(self) -> None:
        """A1: a 30000/1001 fps o texto da camada e a legenda cobrem o último quadro antes de `end_s`."""

        self.assert_text_ends_on_the_last_frame_before_end("fps-29-97", "30000/1001")

    def test_a1_text_and_caption_end_on_the_last_frame_before_end_at_30_fps(self) -> None:
        """A1: a 30 fps o texto da camada e a legenda cobrem o último quadro antes de `end_s`."""

        self.assert_text_ends_on_the_last_frame_before_end("fps-30", "30")

    def test_a1_text_and_caption_end_on_the_last_frame_before_end_at_25_fps_is_preserved(self) -> None:
        """A1 (preservação): a 25 fps, onde a saída está na grade da superfície, o resultado é o mesmo de antes."""

        self.assert_text_ends_on_the_last_frame_before_end("fps-25", "25")


# --- 4. Caixa de fundo (`box`, phase 20) ------------------------------------------------------------


def workflow_graphs(**layer_fields: Any) -> tuple[str, str, dict[str, Any]]:
    """Grafos da full (1280x720) e da preview (704x396) do plano do workflow com `layer_fields` na camada de texto.

    Devolve também a validação interna, de onde saem `plan_sha256` e o estilo normalizado.
    """

    with workspace_tempdir() as workdir:
        copy_workflow(workdir)
        plan = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
        plan["layers"][0].update(layer_fields)
        (workdir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        document, validation = load_validated_plan(workdir)
        full = build_ffmpeg_graph(document, with_full_width(validation, 1_280), canvas_width=1_280, canvas_height=720)
        preview = build_ffmpeg_graph(document, with_full_width(validation, 1_280), canvas_width=704, canvas_height=396)
    return full.filter_complex, preview.filter_complex, validation


def drawtext_texts(graph: str) -> list[str]:
    """Textos (já escapados) dos `drawtext` do grafo, na ordem em que aparecem."""

    return re.findall(r"text='((?:[^'\\]|\\.)*)'", graph)


class TextBoxGraphTests(unittest.TestCase):
    """A7, A8 (ordem) e A11 no grafo: escala da folga, mesma quebra na preview e grafo da 2.12.0 sem `box`."""

    LONG_TEXT = "um dois tres quatro cinco seis sete oito nove dez onze doze treze quatorze"

    @classmethod
    def setUpClass(cls) -> None:
        """Exige FFprobe local (o plano do fixture é validado de verdade) e o fixture do workflow."""

        require_tools("ffprobe")
        require_fixtures(WORKFLOW_PLAN)

    def test_a11_without_box_the_graph_and_the_plan_hash_are_the_recorded_ones(self) -> None:
        """A11: sem `box` o grafo da full é o gravado da 2.12.0 (hash) e o `plan_sha256` é o do documento."""

        full, preview, validation = workflow_graphs()

        # Sem o timestamp refeito no posicionamento do áudio da 2.16.1 (`without_position_retiming`) e sem a grade de quadros
        # do plano da 2.25.0 (`without_frame_grid`).
        self.assertEqual(hashlib.sha256(without_position_retiming(without_frame_grid(full)).encode("utf-8")).hexdigest(),
                         GOLDEN_WORKFLOW_FULL_TEXT_GRAPH_SHA256_1280)
        for forbidden in ("boxborderw", "textbox", "box=1"):
            self.assertNotIn(forbidden, full)
            self.assertNotIn(forbidden, preview)
        self.assertEqual(validation["_text_styles"], {})
        with workspace_tempdir() as workdir:
            copy_workflow(workdir)
            document = json.loads((workdir / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(validation["plan_sha256"], canonical_sha256(document))

    def test_box_is_its_own_surface_drawn_with_the_drawtext_box_and_the_opacity_in_the_alpha(self) -> None:
        """A caixa é uma superfície opaca da cor dela (`box=1`, `boxborderw` = folga), com o alfa da opacidade no fim."""

        full, _, _ = workflow_graphs(box={"color": "#112233", "opacity": 0.4, "padding_px": 24}, align="left")

        box_surface = next(part for part in full.split(";") if part.endswith("[textbox0]"))
        self.assertTrue(box_surface.startswith("color=c=#112233@0:"), box_surface)
        self.assertIn("fontcolor=#112233:", box_surface)
        self.assertIn("box=1:boxcolor=#112233:boxborderw=24", box_surface)
        self.assertIn("x=24:y=24", box_surface)  # o texto entra deslocado pela folga
        self.assertTrue(box_surface.endswith("colorchannelmixer=aa=0.4[textbox0]"), box_surface)
        self.assertEqual(box_surface.count("trim="), 1)  # um quadro só, como o texto e a sombra
        self.assertNotIn("@0.4", box_surface)  # `boxcolor=cor@alfa` não compõe certo (tests/test_text_box_probe.py)

    def test_opacity_one_has_no_alpha_mixer_and_zero_keeps_a_transparent_box(self) -> None:
        """Opacidade 1 não acrescenta filtro à caixa; opacidade 0 entra como `aa=0`."""

        opaque, _, _ = workflow_graphs(box={})
        clear, _, _ = workflow_graphs(box={"opacity": 0})

        self.assertTrue(next(p for p in opaque.split(";") if p.endswith("[textbox0]")).endswith("boxborderw=10[textbox0]"))
        self.assertTrue(next(p for p in clear.split(";") if p.endswith("[textbox0]")).endswith("colorchannelmixer=aa=0[textbox0]"))

    def test_a7_preview_scales_the_padding_and_wraps_like_the_full(self) -> None:
        """A7: folga 10 na preview 704/1280 é 6 (5,5 sobe); o texto quebrado da full e o da preview são o mesmo."""

        full, preview, _ = workflow_graphs(box={"padding_px": 10}, text=self.LONG_TEXT, align="left")

        self.assertIn("boxborderw=10", full)
        self.assertNotIn("boxborderw=6", full)
        self.assertIn("boxborderw=6", preview)
        self.assertNotIn("boxborderw=10", preview)
        self.assertEqual(_scaled_style_pixels(10, 704, 1_280), 6)
        self.assertIn("x=6:y=6", preview)
        self.assertIn("x=10:y=10", full)
        self.assertEqual(drawtext_texts(full), drawtext_texts(preview))
        self.assertGreater(len(drawtext_texts(full)[0].split("\n")), 1)  # a quebra automática está ativa neste texto

    def test_wrap_width_discounts_both_paddings_of_the_full(self) -> None:
        """A quebra usa a largura da camada menos as duas folgas (294 - 80 = 214 px), medida pelos glifos da fonte.

        Desde a 2.17.0 a largura é a real (`render/glyphs.py`): cada linha cabe na largura disponível e a palavra seguinte
        não caberia nela (quebra gulosa), na camada sem caixa (294 px) e com a folga de 40 px dos dois lados (214 px).
        """

        plain, _, validation = workflow_graphs(text=self.LONG_TEXT, align="left")
        boxed, _, _ = workflow_graphs(box={"padding_px": 40}, text=self.LONG_TEXT, align="left")
        (font_file,) = set(validation["_resolved_font_files"].values())
        metrics = glyphs.font_metrics(font_file)
        self.assertIsNotNone(metrics)

        def width(text: str) -> float:
            return metrics.width(text, 32)

        for lines, available in ((drawtext_texts(plain)[0].split("\n"), 294),
                                 (drawtext_texts(boxed)[0].split("\n"), 214)):
            with self.subTest(largura=available):
                self.assertGreater(len(lines), 1)
                for line, following in zip(lines, lines[1:] + [None]):
                    self.assertLessEqual(width(line), available, line)
                    if following is not None:
                        self.assertGreater(width(f"{line} {following.split()[0]}"), available, line)
        self.assertGreater(len(drawtext_texts(boxed)[0].split("\n")), len(drawtext_texts(plain)[0].split("\n")))

    def test_a8_order_is_box_then_shadow_then_text_and_the_label_stays_the_same(self) -> None:
        """A8 no grafo: caixa embaixo, sombra sobre ela, texto por cima; o rótulo `textlayerN` e o resto do grafo não mudam."""

        full, _, _ = workflow_graphs(
            box={}, shadow={"offset_x_px": 4, "offset_y_px": 4, "blur_px": 0}, outline={"width_px": 2},
        )

        self.assertIn("[textbox0][textshadow0]overlay=format=auto[textboxshadow0];", full)
        layer = next(part for part in full.split(";") if part.endswith("[textlayer0]"))
        self.assertTrue(layer.startswith("[textboxshadow0][textface0]overlay=format=auto,loop="), layer)
        self.assertIn("[vconcat][textlayer0]overlay=x=", full)

    def test_text_is_offset_by_the_padding_per_alignment(self) -> None:
        """Esquerda: x = folga; centro: centrado na superfície; direita: recuo da folga; topo: y = folga."""

        left, _, _ = workflow_graphs(box={"padding_px": 7}, align="left")
        center, _, _ = workflow_graphs(box={"padding_px": 7}, align="center")
        right, _, _ = workflow_graphs(box={"padding_px": 7}, align="right")

        self.assertIn("x=7:y=7", left)
        self.assertIn("x=(w-text_w)/2:y=7", center)
        self.assertIn("x=w-text_w-7:y=7", right)


BOX_RENDER_LAYERS: dict[str, dict[str, Any]] = {
    # nome: campos da camada (posição normalizada no 16:9); todas com "Arial Bold", branco, sem quebra automática
    "opaque": {"x": 0.02, "y": 0.05, "width": 0.2, "height": 0.4, "text": "I", "size_px": 100,
               "box": {"color": "#FF0000", "opacity": 1, "padding_px": 10}},
    "clear": {"x": 0.24, "y": 0.05, "width": 0.2, "height": 0.4, "text": "I", "size_px": 100,
              "box": {"color": "#FF0000", "opacity": 0, "padding_px": 10}},
    "half": {"x": 0.46, "y": 0.05, "width": 0.2, "height": 0.4, "text": "I", "size_px": 100,
             "box": {"color": "#FF0000", "opacity": 0.5, "padding_px": 10}},
    "pad100": {"x": 0.68, "y": 0.05, "width": 0.3, "height": 0.43, "text": "I", "size_px": 60,
               "box": {"color": "#FF0000", "padding_px": 100}},
    "pad0": {"x": 0.68, "y": 0.7, "width": 0.3, "height": 0.28, "text": "I", "size_px": 60,
             "box": {"color": "#FF0000", "padding_px": 0}},
    "block": {"x": 0.02, "y": 0.5, "width": 0.4, "height": 0.45, "text": "WWWWWWWW\nW\nWWWW", "size_px": 40,
              "box": {"color": "#FF0000", "padding_px": 20}},
    "oneline": {"x": 0.45, "y": 0.52, "width": 0.4, "height": 0.15, "text": "WWWWWWWW", "size_px": 40,
                "box": {"color": "#FF0000", "padding_px": 20}},
    "combo": {"x": 0.45, "y": 0.7, "width": 0.2, "height": 0.28, "text": "I", "size_px": 100,
              "box": {"color": "#FF0000", "padding_px": 20},
              "shadow": {"offset_x_px": 8, "offset_y_px": 8, "blur_px": 0, "color": "#0000FF", "opacity": 1},
              "outline": {"width_px": 4, "color": "#00FF00"}},
}
"""Letreiros do render real da caixa, em posições que não se sobrepõem; valores em pixels da largura da full (1280)."""

RENDER_W, RENDER_H = 1_280, 720
COLOR_TOLERANCE = 16
"""Tolerância por canal: o x264 em crf 23 e o croma 4:2:0 deslocam poucos níveis no miolo de áreas chapadas."""


def box_render_plan() -> dict[str, Any]:
    """Plano 16:9 de um segmento mudo de 1,5 s sobre a fonte clara com os letreiros de `BOX_RENDER_LAYERS`."""

    plan = style_render_plan("16:9", "preserve")
    plan["layers"] = [
        {"type": "text", "start_s": 0.2, "end_s": 1.3, "font": "Arial Bold", "color": "#FFFFFF", "align": "left",
         "wrap": False, **copy.deepcopy(fields)}
        for fields in BOX_RENDER_LAYERS.values()
    ]
    return plan


def layer_region(name: str) -> tuple[int, int, int, int]:
    """Retângulo `(esquerda, topo, direita, base)` do letreiro no quadro de 1280x720, calculado à parte do grafo."""

    fields = BOX_RENDER_LAYERS[name]
    return (
        int(fields["x"] * RENDER_W), int(fields["y"] * RENDER_H),
        min(RENDER_W, math.ceil((fields["x"] + fields["width"]) * RENDER_W)),
        min(RENDER_H, math.ceil((fields["y"] + fields["height"]) * RENDER_H)),
    )


def find_pixels(frame: "Frame", name: str, predicate: Any) -> tuple[int, int, int, int] | None:
    """Retângulo `(esquerda, topo, direita, base)` inclusivo dos pixels do letreiro que satisfazem `predicate(r, g, b)`."""

    left, top, right, bottom = layer_region(name)
    points = [
        (x, y) for y in range(top, bottom) for x in range(left, right) if predicate(*frame.rgb(x, y))
    ]
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def is_red(red: int, green: int, blue: int) -> bool:
    """Pixel da caixa vermelha opaca (os canais seguem a cor `#FF0000` dentro da tolerância)."""

    return red > 255 - COLOR_TOLERANCE and green < COLOR_TOLERANCE and blue < COLOR_TOLERANCE


def is_white(red: int, green: int, blue: int) -> bool:
    """Pixel do miolo branco do texto (o fundo claro tem 224 e a caixa vermelha tem verde 0)."""

    return min(red, green, blue) > 240


def white_stem(frame: "Frame", name: str) -> tuple[int, int]:
    """Canto `(esquerda, topo)` da haste branca do "I" do letreiro, contando só colunas e linhas com 5 pixels ou mais."""

    left, top, right, bottom = layer_region(name)
    columns: dict[int, int] = {}
    rows: dict[int, int] = {}
    for y in range(top, bottom):
        for x in range(left, right):
            if is_white(*frame.rgb(x, y)):
                columns[x] = columns.get(x, 0) + 1
                rows[y] = rows.get(y, 0) + 1
    stem_columns = [x for x, count in columns.items() if count >= MIN_STEM_PIXELS]
    stem_rows = [y for y, count in rows.items() if count >= MIN_STEM_PIXELS]
    if not stem_columns or not stem_rows:
        raise AssertionError(f"nenhuma haste branca no letreiro {name}")
    return min(stem_columns), min(stem_rows)


class TextBoxRenderTests(unittest.TestCase):
    """A3 a A6 e A8 em pixels do quadro da full: cor, opacidade, folga, caixa única e ordem de desenho."""

    @classmethod
    def setUpClass(cls) -> None:
        """Renderiza uma vez a full 16:9 com todos os letreiros e lê o quadro de 0,7 s."""

        require_tools("ffmpeg", "ffprobe")
        cls.root = PROJECT_ROOT / f"tmp-text-box-{uuid4().hex}"
        cls.root.mkdir()
        cls.addClassCleanup(remove_tree, cls.root)
        (cls.root / "sources").mkdir()
        create_light_source(cls.root / "sources" / "light.mp4")
        (cls.root / "plan.json").write_text(json.dumps(box_render_plan()), encoding="utf-8")
        approve_workdir(cls.root)
        render_full(cls.root)
        cls.frame = Frame(read_rgb_frame(cls.root / "full.mp4", RENDER_W, RENDER_H), RENDER_W, RENDER_H)

    def assert_color(self, x: int, y: int, expected: tuple[int, int, int]) -> None:
        """O pixel (x, y) tem a cor esperada em cada canal, dentro de `COLOR_TOLERANCE`."""

        actual = self.frame.rgb(x, y)
        for channel, (got, want) in enumerate(zip(actual, expected)):
            self.assertLessEqual(abs(got - want), COLOR_TOLERANCE, f"canal {channel} de ({x}, {y}): {actual} != {expected}")

    def test_a3_opaque_red_box_has_the_color_inside_and_the_video_outside(self) -> None:
        """A3: pixel dentro da caixa e fora dos glifos é vermelho; pixel fora da caixa é o vídeo de baixo (224)."""

        left, top, _, _ = layer_region("opaque")
        box = find_pixels(self.frame, "opaque", is_red)
        self.assertIsNotNone(box)
        self.assert_color(left + 3, top + 3, (255, 0, 0))
        self.assert_color(box[2] - 3, box[3] - 3, (255, 0, 0))
        self.assert_color(box[2] + 6, top + 3, (224, 224, 224))
        self.assert_color(left + 3, box[3] + 6, (224, 224, 224))

    def test_a4_opacity_zero_shows_the_video_and_half_opacity_blends_it(self) -> None:
        """A4: opacidade 0 deixa os pixels da caixa iguais ao vídeo; 0,5 dá a média entre o vídeo e a cor."""

        clear_left, clear_top, _, _ = layer_region("clear")
        half_left, half_top, _, _ = layer_region("half")
        self.assert_color(clear_left + 3, clear_top + 3, (224, 224, 224))
        self.assertIsNone(find_pixels(self.frame, "clear", is_red))
        self.assert_color(half_left + 3, half_top + 3, (240, 112, 112))  # (224 + 255) / 2, (224 + 0) / 2

    def test_a5_padding_100_starts_the_box_at_the_layer_corner_and_the_text_100_px_later(self) -> None:
        """A5: com folga 100 a caixa começa no canto da camada, o texto 100 px depois e nenhuma borda é recortada."""

        left, top, right, bottom = layer_region("pad100")
        box = find_pixels(self.frame, "pad100", is_red)
        control = find_pixels(self.frame, "pad0", is_red)
        self.assertIsNotNone(box)
        self.assertIsNotNone(control)
        self.assertLessEqual(abs(box[0] - left), 1)
        self.assertLessEqual(abs(box[1] - top), 1)
        self.assertLess(box[2], right - 2)  # direita e base da caixa inteiras, dentro da camada
        self.assertLess(box[3], bottom - 2)
        # A caixa cresce 200 px (duas folgas) sobre a de folga 0, que só cobre o texto.
        self.assertLessEqual(abs((box[2] - box[0]) - (control[2] - control[0]) - 200), 2)
        self.assertLessEqual(abs((box[3] - box[1]) - (control[3] - control[1]) - 200), 2)
        # O texto começa 100 px depois do canto: a haste fica a 100 px do que ela tem sem folga.
        stem_x, stem_y = white_stem(self.frame, "pad100")
        control_x, control_y = white_stem(self.frame, "pad0")
        control_left, control_top, _, _ = layer_region("pad0")
        self.assertLessEqual(abs((stem_x - left) - (control_x - control_left) - 100), 2)
        self.assertLessEqual(abs((stem_y - top) - (control_y - control_top) - 100), 2)

    def test_a6_three_lines_get_one_continuous_box_as_wide_as_the_longest_line(self) -> None:
        """A6: três linhas desiguais têm uma caixa só, da largura da linha mais longa (a de uma linha só) mais as folgas."""

        block = find_pixels(self.frame, "block", is_red)
        one_line = find_pixels(self.frame, "oneline", is_red)
        self.assertIsNotNone(block)
        self.assertIsNotNone(one_line)
        self.assertLessEqual(abs((block[2] - block[0]) - (one_line[2] - one_line[0])), 2)
        self.assertGreater(block[3] - block[1], 2 * (one_line[3] - one_line[1]))  # três linhas de altura
        # Contínua: na altura da linha curta do meio a caixa ainda chega à borda direita (não é uma caixa por linha).
        middle = (block[1] + block[3]) // 2
        self.assert_color(block[2] - 3, middle, (255, 0, 0))
        for y in range(block[1] + 2, block[3] - 2, 7):
            self.assert_color(block[0] + 3, y, (255, 0, 0))
            self.assert_color(block[2] - 3, y, (255, 0, 0))

    def test_a8_shadow_falls_over_the_box_and_the_outlined_text_over_the_shadow(self) -> None:
        """A8: no mesmo letreiro, a sombra azul é vista sobre a caixa vermelha e o miolo branco e o contorno ficam por cima."""

        box = find_pixels(self.frame, "combo", is_red)
        self.assertIsNotNone(box)
        stem_x, stem_y = white_stem(self.frame, "combo")
        middle = stem_y + 40
        stem_right = max(
            x for x in range(stem_x, layer_region("combo")[2]) if is_white(*self.frame.rgb(x, middle))
        )
        self.assert_color(stem_x + 3, middle, (255, 255, 255))  # texto por cima da sombra
        self.assert_color(stem_right + 4, middle, (0, 255, 0))  # contorno verde (4 px) junto ao miolo; +1 e +2 sofrem o croma 4:2:0
        self.assert_color(stem_right + 9, middle, (0, 0, 255))  # sombra azul sobre a caixa, além do contorno
        self.assertTrue(box[0] < stem_x < stem_right + 9 < box[2])
        self.assert_color(box[0] + 3, middle, (255, 0, 0))  # e a caixa continua embaixo, fora da sombra


if __name__ == "__main__":
    unittest.main()
