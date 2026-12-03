"""Testes do contrato local de capacidades e da recomendação determinística."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
import shutil
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import patch
from uuid import uuid4

from editor.analysis import captions as caption_suggestions
from editor.analysis import cuts as cuts_module
from editor import dependencies as editor_dependencies
from editor import media
from editor.analysis.transcript import MAX_TRANSCRIPTION_BYTES
from editor.analysis.frames import FRAME_PIXEL_FORMAT
from editor.capabilities import choose_recommendation, collect_capabilities
from editor.contracts import CLI_VERSION, CliError
from editor.integrity import approval as approval_module
from editor.plan import schema as plan_schema
from editor.render import live
from editor.render.preview import (
    CPU_ENCODER_PRESET,
    CPU_VIDEO_ENCODER,
    DEFAULT_QUALITY,
    GPU_ENCODER_PRESET,
    MAX_PREVIEW_DIMENSION,
    QUALITY_CHOICES,
    QUALITY_PRESETS,
)
from editor.ui import instance as ui_instance
from editor.ui import limits as ui_limits
from editor.render import proxy as proxy_module
from editor.ui import review as ui_review
from editor.ui import server as ui_server
from editor import workdir as workdir_module
from editor.whisper_backend import resolve_config
from tests.support import remove_tree


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src" / "editor"
DOCUMENTATION_PATHS = (
    PROJECT_ROOT / "skills" / "vibe-editor" / "SKILL.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "installation.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "youtube-editing.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "source-preparation.md",
    # Referências por tópico que saíram do SKILL.md na 2.18.0.
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "plano-recursos.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "analise-fala.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "revisao.md",
    PROJECT_ROOT / "skills" / "vibe-editor" / "references" / "entrega.md",
    PROJECT_ROOT / "docs" / "estrutura.md",
    PROJECT_ROOT / "docs" / "ferramentas.md",
)
# Documentação pública do projeto: mapa de estrutura e ferramentas, que saíram do AGENTS.md para docs/.
# O AGENTS.md e os perfis de canal ficam só no repositório privado e são conferidos em `tests/test_private_docs.py`.
PROJECT_DOC_PATHS = DOCUMENTATION_PATHS[-2:]


def run_module(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Executa o ponto de entrada real para validar o contrato consumido por agentes."""

    return subprocess.run(
        [sys.executable, "-m", "editor", *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        # A borda emite UTF-8; o decoder do teste não deve depender da code page do Windows.
        encoding="utf-8",
        check=False,
    )


@contextmanager
def workspace_tempdir() -> Iterator[Path]:
    """Cria fixture temporária dentro do workspace, compatível com a ACL do host gerenciado."""

    temporary_path = PROJECT_ROOT / f"tmp-capabilities-{uuid4().hex}"
    temporary_path.mkdir()
    try:
        yield temporary_path
    finally:
        remove_tree(temporary_path)


class CapabilitiesTests(unittest.TestCase):
    """Garante consulta local estável mesmo quando componentes opcionais estão ausentes."""

    def test_process_returns_stable_json_envelope(self) -> None:
        """Confirma que a CLI real retorna capacidades sem prompt, traceback ou stderr."""

        result = run_module("capabilities", "--json")
        payload = json.loads(result.stdout)
        data = payload["data"]

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["command"], "capabilities")
        self.assertEqual(data["cli_version"], "2.26.0")
        for key in (
            "system",
            "dependencies",
            "models",
            "devices",
            "formats",
            "limits",
            "operations",
            "recommendation",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["operations"]["capabilities"]["status"], "available")
        self.assertEqual(data["operations"]["init"]["status"], "available")
        self.assertEqual(data["plan"]["schema_version"], 2)
        # Phase 6: descoberta usa as mesmas fontes de contrato da sugestão e validação.
        suggest = data["operations"]["captions_suggest"]
        self.assertEqual(suggest["status"], "available")
        self.assertFalse(suggest["writes_files"])
        self.assertFalse(suggest["translates"])
        self.assertEqual(suggest["max_chars"], {"default": caption_suggestions.SUGGEST_MAX_CHARS_DEFAULT, "min": caption_suggestions.SUGGEST_MAX_CHARS_MIN, "max": caption_suggestions.SUGGEST_MAX_CHARS_MAX})
        self.assertEqual(suggest["max_duration_s"], {"default": caption_suggestions.SUGGEST_MAX_DURATION_DEFAULT_S, "min": caption_suggestions.SUGGEST_MAX_DURATION_MIN_S, "max": caption_suggestions.SUGGEST_MAX_DURATION_MAX_S})
        self.assertEqual(suggest["pause_break_s"], caption_suggestions.SUGGEST_PAUSE_BREAK_S)
        self.assertEqual(suggest["sentence_end_chars"], list(caption_suggestions.SUGGEST_SENTENCE_END_CHARS))
        self.assertEqual(suggest["max_transcription_bytes"], MAX_TRANSCRIPTION_BYTES)
        captions = data["plan"]["captions"]
        for key, constant in (("fields", "CAPTIONS_FIELDS"), ("required", "CAPTIONS_FIELDS"), ("item_fields", "CAPTION_ITEM_FIELDS"), ("item_required", "CAPTION_ITEM_FIELDS"), ("style_fields", "CAPTION_STYLE_FIELDS")):
            self.assertEqual(captions[key], sorted(getattr(plan_schema, constant)))
        for key, constant in (("align_default", "DEFAULT_CAPTION_ALIGN"), ("default_boxes", "DEFAULT_CAPTION_BOXES"), ("min_items", "MIN_CAPTION_ITEMS"), ("max_items", "MAX_CAPTION_ITEMS"), ("max_text_chars", "MAX_CAPTION_TEXT_CHARS"), ("max_duration_s", "MAX_CAPTION_DURATION_SECONDS"), ("min_occurrence_s", "MIN_CAPTION_OCCURRENCE_SECONDS"), ("overlap_tolerance_s", "CAPTION_OVERLAP_TOLERANCE_SECONDS")):
            self.assertEqual(captions[key], getattr(plan_schema, constant))
        self.assertEqual(captions["time_reference"], "source")
        self.assertEqual(captions["style_required"], ["font", "size_px", "color"])
        self.assertEqual(captions["mapping"]["loop_tracks"], "ignored")
        self.assertEqual(captions["mapping"]["envelope_fields"], ["items", "occurrences", "unplaced"])

        # Phase 5 acrescentou campos ao perfil (proporções, canvas, upscale); a igualdade exata do
        # contrato anterior vale sobre as chaves que já existiam, que não foram removidas nem renomeadas.
        legacy_profile_keys = (
            "aspect_ratio",
            "max_full_width_default",
            "max_full_width_min",
            "max_full_width_max",
            "max_full_width_step",
        )
        self.assertEqual(
            {key: data["plan"]["profile"][key] for key in legacy_profile_keys},
            {
                "aspect_ratio": "16:9",
                "max_full_width_default": 1_920,
                "max_full_width_min": 32,
                "max_full_width_max": 3_840,
                "max_full_width_step": 32,
            },
        )
        self.assertEqual(data["render"]["filter_transport"], "file")
        self.assertEqual(data["render"]["preview_max_dimension"], 720)
        self.assertEqual(data["render"]["full_default_max_width"], 1_920)
        self.assertEqual(data["render"]["max_command_characters"], editor_dependencies.max_command_characters())
        self.assertEqual(data["transcription"]["word_drift_tolerance_seconds"], 0.5)
        self.assertEqual(
            data["transcription"]["counters"],
            ["discarded_word_count", "clamped_word_count", "discarded_segment_count"],
        )
        self.assertEqual(data["fonts"]["renderer"], "fontfile")
        self.assertEqual(data["limits"]["max_full_width_default"], 1_920)
        self.assertEqual(data["limits"]["max_command_characters"], editor_dependencies.max_command_characters())
        self.assertEqual(data["formats"]["image"], ["png", "jpg", "jpeg", "webp"])
        self.assertEqual(data["limits"]["max_layers"], 1_000)
        self.assertEqual(data["limits"]["max_cuts"], 999)
        self.assertEqual(data["limits"]["max_cut_duration_seconds"], 30.0)
        self.assertEqual(data["limits"]["motion_zoom_min"], 0.5)
        self.assertEqual(data["limits"]["motion_zoom_max"], 4.0)
        self.assertEqual(data["limits"]["max_image_size_bytes"], 100 * 1024**2)
        self.assertEqual(data["limits"]["max_image_dimension"], 8_192)
        self.assertEqual(data["limits"]["max_video_dimension"], 8_192)
        self.assertNotIn("max_overlays", data["limits"])
        self.assertIn(data["recommendation"]["status"], {"recommended", "missing"})

        # Phase 4: operação `proxy build`, janelas de decode e `--proxy` da preview.
        proxy_build = data["operations"]["proxy_build"]
        self.assertIn(proxy_build["status"], {"available", "missing", "unsupported"})
        self.assertEqual(proxy_build["requires"], ["ffmpeg", "ffprobe", "libx264"])
        windows = data["render"]["decode_windows"]
        self.assertEqual(windows["default"], "on")
        self.assertEqual(windows["applies_to"], ["render_preview", "render_full"])
        self.assertEqual(windows["source_kinds"], ["video"])
        self.assertEqual(windows["merge_gap_seconds"], 2.0)
        self.assertEqual(windows["end_slack_seconds"], 0.5)
        self.assertEqual(windows["max_windows_per_source"], 8)
        self.assertEqual(windows["max_video_inputs"], 24)
        self.assertEqual(windows["min_read_reduction"], 0.2)
        self.assertEqual(windows["fallback"], "unwindowed")
        proxy = data["render"]["proxy"]
        self.assertEqual(proxy["flag"], "--proxy")
        self.assertEqual(proxy["modes"], ["auto", "off"])
        self.assertEqual(proxy["default"], "auto")
        self.assertEqual(proxy["applies_to"], ["render_preview"])
        self.assertEqual(proxy["build_command"], "proxy build")
        self.assertIs(proxy["automatic_build"], False)
        self.assertEqual(proxy["directory"], "proxy")
        self.assertEqual(
            proxy["eligibility"],
            {
                "source_kinds": ["video"],
                "width_greater_than": 1_280,
                "height_greater_than": 720,
                "match": "any_dimension",
            },
        )
        self.assertEqual(
            proxy["parameters"],
            {
                "version": 1,
                "max_width": 1_280,
                "max_height": 720,
                "upscale": False,
                "encoder": "libx264",
                "preset": "veryfast",
                "pixel_format": "yuv420p",
                "gop": 15,
                "crf": 20,
                "audio": "copy",
            },
        )

    def test_plan_exposes_aspect_ratios_canvas_and_reframe_from_the_constants(self) -> None:
        """Prova (A8) que proporções, dimensões e limites do `reframe` são os das constantes da validação."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        profile = data["plan"]["profile"]
        reframe = data["plan"]["reframe"]

        # As quatro proporções e, para cada uma, as dimensões de full e preview das mesmas constantes.
        self.assertEqual(profile["aspect_ratios"], ["16:9", "9:16", "1:1", "4:5"])
        self.assertEqual(profile["aspect_ratios"], list(plan_schema.ASPECT_RATIOS))
        self.assertEqual(profile["max_full_width_applies_to"], ["16:9"])
        self.assertEqual(list(profile["canvas"]), list(plan_schema.ASPECT_RATIOS))
        for aspect_ratio, fixed in plan_schema.FIXED_CANVAS_DIMENSIONS.items():
            canvas = profile["canvas"][aspect_ratio]
            self.assertEqual(canvas["kind"], "fixed")
            self.assertEqual((canvas["full"]["width"], canvas["full"]["height"]), fixed["full"])
            self.assertEqual((canvas["preview"]["width"], canvas["preview"]["height"]), fixed["preview"])
            # O lado maior da preview é o teto exposto em `render`, e a full é a de plataforma do plano.
            self.assertEqual(max(fixed["preview"]), MAX_PREVIEW_DIMENSION)
            self.assertEqual(
                plan_schema.canvas_dimensions(aspect_ratio, 3_840, None, final=True), fixed["full"]
            )
            self.assertEqual(
                plan_schema.canvas_dimensions(aspect_ratio, 3_840, None, final=False), fixed["preview"]
            )
        self.assertEqual(
            {
                ratio: (canvas["full"]["width"], canvas["full"]["height"])
                for ratio, canvas in profile["canvas"].items()
                if ratio != "16:9"
            },
            {"9:16": (1_080, 1_920), "1:1": (1_080, 1_080), "4:5": (1_080, 1_350)},
        )

        # O 16:9 é uma regra, e a regra exposta vale na função que o render e a validação usam.
        landscape = profile["canvas"]["16:9"]
        self.assertEqual(landscape["kind"], "source_width")
        self.assertIs(landscape["upscale"], False)
        self.assertEqual(landscape["full"]["max_width"], "profile.max_full_width")
        self.assertEqual(landscape["full"]["max_width_default"], plan_schema.DEFAULT_MAX_FULL_WIDTH)
        self.assertEqual(landscape["preview"]["max_width"], MAX_PREVIEW_DIMENSION)
        full_width, full_height = plan_schema.canvas_dimensions("16:9", 10_000, 1_920, final=True)
        self.assertEqual((full_width, full_height), (1_920, 1_080))
        self.assertEqual(full_width % landscape["full"]["width_alignment"], 0)
        # T5: a full alinha a 16 (canvas legado, preservado enquanto a checagem do MP4 o aceita) e a
        # 32, o da preview, onde o legado seria recusado; os dois valores expostos são os usados.
        self.assertEqual(landscape["full"]["width_alignment"], 16)
        self.assertEqual(landscape["full"]["width_alignment_fallback"], 32)
        self.assertEqual(
            landscape["full"]["width_alignment_fallback"], landscape["preview"]["width_alignment"]
        )
        self.assertEqual(plan_schema.canvas_dimensions("16:9", 1_200, 1_920, final=True), (1_184, 666))
        self.assertEqual(plan_schema.canvas_dimensions("16:9", 3_184, 3_840, final=True), (3_184, 1_790))
        preview_width, preview_height = plan_schema.canvas_dimensions(
            "16:9", 10_000, landscape["preview"]["max_width"], final=False
        )
        self.assertLessEqual(preview_width, MAX_PREVIEW_DIMENSION)
        self.assertEqual(preview_width % landscape["preview"]["width_alignment"], 0)
        self.assertEqual(preview_height, preview_width * 9 // 16)
        # Sem upscale: uma fonte menor que o teto mantém a própria largura.
        self.assertEqual(plan_schema.canvas_dimensions("16:9", 640, 1_920, final=True), (640, 360))

        # Campos novos de `data.profile` e o item de `upscale`.
        self.assertEqual(
            profile["envelope_fields"], ["aspect_ratio", "full_width", "full_height", "upscale"]
        )
        self.assertEqual(
            profile["envelope_fields_landscape_only"], ["max_full_width", "effective_full_width"]
        )
        self.assertEqual(
            profile["upscale"],
            {
                "envelope": "profile.upscale",
                "item_fields": ["segment", "factor"],
                "segment_base": 1,
                "factor_decimals": 2,
                "factor_greater_than": 1.0,
                "blocks_render": False,
            },
        )

        # `reframe`: limites, padrões e regras de convivência, todos das constantes do schema.
        self.assertEqual(reframe["status"], "available")
        self.assertEqual(reframe["field"], "segments[].video.reframe")
        self.assertEqual(reframe["keyframe_fields"], sorted(plan_schema.KEYFRAME_FIELDS))
        self.assertEqual(reframe["max_keyframes"], plan_schema.MAX_REFRAME_KEYFRAMES)
        self.assertEqual(reframe["zoom_min"], plan_schema.REFRAME_ZOOM_MIN)
        self.assertEqual(reframe["zoom_max"], plan_schema.REFRAME_ZOOM_MAX)
        self.assertEqual(reframe["zoom_default"], plan_schema.DEFAULT_REFRAME_ZOOM)
        self.assertEqual(reframe["interpolations"], list(plan_schema.REFRAME_INTERPOLATIONS))
        self.assertEqual(reframe["interpolations"], ["ease", "linear"])
        self.assertEqual(reframe["interpolation_default"], plan_schema.DEFAULT_REFRAME_INTERPOLATION)
        self.assertEqual(reframe["requires_fit"], "crop")
        self.assertEqual(reframe["excludes"], ["motion"])
        self.assertEqual(
            (reframe["max_keyframes"], reframe["zoom_min"], reframe["zoom_max"]), (32, 1.0, 4.0)
        )
        self.assertEqual(data["limits"]["reframe_max_keyframes"], plan_schema.MAX_REFRAME_KEYFRAMES)
        self.assertEqual(data["limits"]["reframe_zoom_min"], plan_schema.REFRAME_ZOOM_MIN)
        self.assertEqual(data["limits"]["reframe_zoom_max"], plan_schema.REFRAME_ZOOM_MAX)

        # `motion` segue como estava e o texto informa onde `size_px` é definido.
        self.assertEqual(data["plan"]["motion"]["zoom_min"], plan_schema.MOTION_ZOOM_MIN)
        self.assertEqual(data["plan"]["motion"]["zoom_max"], plan_schema.MOTION_ZOOM_MAX)
        self.assertEqual(data["render"]["text_size"]["size_px_reference"], "full_width")

    def test_a24_plan_exposes_the_text_box_from_the_constants_and_no_longer_lists_background_as_missing(self) -> None:
        """A24: a caixa de fundo (campos, faixas, padrões, escala e ordem de desenho) é lida das constantes da validação."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        style = data["plan"]["layers"]["text_style"]
        box = style["box"]

        self.assertNotIn("background_box", style)
        self.assertEqual(box["fields"], sorted(plan_schema.BOX_FIELDS))
        self.assertEqual(box["fields"], ["color", "mode", "opacity", "padding_px"])
        self.assertEqual((box["modes"], box["mode_default"]), (["block", "line"], "block"))
        self.assertEqual(box["required"], [])  # `box: {}` vale
        self.assertEqual(box["applies_to"], ["layers[].box", "captions.style.box"])
        self.assertEqual(
            (box["color_default"], box["opacity_min"], box["opacity_max"], box["opacity_default"]),
            (plan_schema.DEFAULT_BOX_COLOR, plan_schema.BOX_OPACITY_MIN, plan_schema.BOX_OPACITY_MAX, plan_schema.DEFAULT_BOX_OPACITY),
        )
        self.assertEqual(
            (box["padding_px_min"], box["padding_px_max"], box["padding_px_default"]),
            (plan_schema.BOX_PADDING_MIN, plan_schema.BOX_PADDING_MAX, plan_schema.DEFAULT_BOX_PADDING_PX),
        )
        self.assertEqual(("#000000", 0.0, 1.0, 1.0), (box["color_default"], box["opacity_min"], box["opacity_max"], box["opacity_default"]))
        self.assertEqual((0, 100, 10), (box["padding_px_min"], box["padding_px_max"], box["padding_px_default"]))
        self.assertEqual(box["padding_px_reference"], "full_width")
        self.assertEqual(box["preview_scaling"], "proportional_to_width")
        self.assertEqual(box["draw_order"], ["box", "shadow", "text"])
        self.assertEqual(box["granularity"], "block")
        self.assertIs(box["wrap_discounts_padding"], True)
        self.assertIn("box", plan_schema.TEXT_LAYER_FIELDS)
        self.assertIn("box", plan_schema.CAPTION_STYLE_FIELDS)
        self.assertNotIn("box", plan_schema.IMAGE_LAYER_FIELDS | plan_schema.VIDEO_LAYER_FIELDS)
        captions = data["plan"]["captions"]
        self.assertIn("box", captions["style_fields"])
        self.assertEqual(captions["style_fields"], sorted(plan_schema.CAPTION_STYLE_FIELDS))
        joined = " ".join(captions["limitations"])
        self.assertNotIn("fundo", joined)
        self.assertNotIn("SRT", joined)
        self.assertNotIn("VTT", joined)

    def test_a16_plan_exposes_luts_look_full_range_and_the_hdr_warning_from_the_constants(self) -> None:
        """A16: `plan.color` anuncia `input_lut`, `look` com faixa e padrão, os limites do `.cube`, a faixa cheia e o aviso HDR."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        color = data["plan"]["color"]
        self.assertEqual(data["cli_version"], "2.26.0")
        self.assertEqual(color["input_lut"]["field"], "sources[].input_lut")
        self.assertEqual(color["look"]["field"], "segments[].video.look")
        self.assertEqual(color["look"]["fields"], sorted(plan_schema.LOOK_FIELDS))
        self.assertEqual(color["look"]["defaults"], {"intensity": plan_schema.LOOK_DEFAULTS["intensity"]})
        self.assertEqual(color["look"]["ranges"], {"intensity": list(plan_schema.LOOK_RANGES["intensity"])})
        self.assertEqual(
            (color["cube"]["extension"], color["cube"]["max_bytes"], color["cube"]["lut_3d_size"]),
            (plan_schema.CUBE_EXTENSION, plan_schema.CUBE_MAX_BYTES, list(plan_schema.CUBE_SIZE_RANGE)),
        )
        # Valores do contrato escritos à parte.
        self.assertEqual((color["cube"]["extension"], color["cube"]["max_bytes"], color["cube"]["lut_3d_size"]), (".cube", 16 * 1024**2, [2, 65]))
        self.assertEqual(color["look"]["defaults"], {"intensity": 1.0})
        self.assertEqual(color["look"]["ranges"], {"intensity": [0.0, 1.0]})
        self.assertIn("yuvj420p", color["full_range"]["hevc_pixel_formats"])
        self.assertTrue(color["full_range"]["accepted"])
        self.assertIn("HDR_NOT_TONEMAPPED", color["warnings"])
        self.assertEqual(color["warnings_in"], ["plan validate", "render preview", "render full"])

    def test_a24_render_captions_operation_describes_formats_barrier_and_destination(self) -> None:
        """A24: `operations.render_captions` anuncia comando, formatos, barreira de aprovação, destino, erros e envelope."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        export = data["operations"]["render_captions"]

        self.assertEqual(export["command"], "render captions")
        self.assertEqual(export["status"], data["operations"]["plan_validate"]["status"])
        self.assertEqual(export["formats"], ["srt", "vtt"])
        self.assertEqual(export["files"], {"srt": "captions.srt", "vtt": "captions.vtt"})
        self.assertEqual(export["destination"], "plan_directory")
        self.assertEqual(export["required"], ["format"])
        self.assertEqual(export["optional"], ["workdir", "plan"])
        self.assertEqual(export["approval_barrier"]["same_as"], "render_full")
        self.assertEqual(export["approval_barrier"]["required"], "APPROVAL_REQUIRED")
        self.assertEqual(export["approval_barrier"]["stale"], "APPROVAL_STALE")
        self.assertEqual(export["no_captions_error"], "CAPTIONS_REQUIRED")
        self.assertIn("OUTPUT_INVALID", export["errors"])
        self.assertEqual(
            export["envelope_fields"],
            ["artifact_path", "relative_artifact_path", "format", "cue_count", "plan_sha256", "warnings"],
        )
        self.assertEqual(export["warnings"], {"CAPTIONS_UNPLACED": "itens sem ocorrência na timeline ficam fora do arquivo"})
        self.assertEqual(export["publication"], "atomic_replace")
        self.assertIs(export["touches_approval"], False)
        self.assertIs(export["renders_media"], False)
        self.assertEqual(export["encoding"], "utf-8-no-bom-lf")
        self.assertEqual(export["time_rounding"], "milliseconds_half_up")
        self.assertEqual(export["vtt_escapes"], ["&", "<", ">"])

    def test_plan_exposes_text_shadow_and_outline_from_the_constants(self) -> None:
        """Prova (A12) que as faixas, os campos e os padrões de `shadow` e `outline` são os das constantes da validação."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        style = data["plan"]["layers"]["text_style"]
        shadow, outline = style["shadow"], style["outline"]

        self.assertEqual(style["status"], "available")
        self.assertEqual(style["applies_to"], ["text"])
        self.assertEqual(style["pixel_reference"], "full_width")
        self.assertEqual(style["preview_scaling"], "proportional_to_width")
        self.assertEqual(style["clipped_by"], "layer_box")
        self.assertNotIn("background_box", style)  # a caixa de fundo existe desde a 2.13.0 (`style["box"]`)

        self.assertEqual(shadow["field"], "layers[].shadow")
        self.assertEqual(shadow["fields"], sorted(plan_schema.SHADOW_FIELDS))
        self.assertEqual(shadow["required"], sorted(plan_schema.SHADOW_REQUIRED_FIELDS))
        self.assertEqual(shadow["offset_px_min"], plan_schema.SHADOW_OFFSET_MIN)
        self.assertEqual(shadow["offset_px_max"], plan_schema.SHADOW_OFFSET_MAX)
        self.assertEqual(shadow["blur_px_min"], plan_schema.SHADOW_BLUR_MIN)
        self.assertEqual(shadow["blur_px_max"], plan_schema.SHADOW_BLUR_MAX)
        self.assertEqual(shadow["color_default"], plan_schema.DEFAULT_SHADOW_COLOR)
        self.assertEqual(shadow["opacity_min"], plan_schema.SHADOW_OPACITY_MIN)
        self.assertEqual(shadow["opacity_max"], plan_schema.SHADOW_OPACITY_MAX)
        self.assertEqual(shadow["opacity_default"], plan_schema.DEFAULT_SHADOW_OPACITY)

        self.assertEqual(outline["field"], "layers[].outline")
        self.assertEqual(outline["fields"], sorted(plan_schema.OUTLINE_FIELDS))
        self.assertEqual(outline["required"], sorted(plan_schema.OUTLINE_REQUIRED_FIELDS))
        self.assertEqual(outline["width_px_min"], plan_schema.OUTLINE_WIDTH_MIN)
        self.assertEqual(outline["width_px_max"], plan_schema.OUTLINE_WIDTH_MAX)
        self.assertEqual(outline["color_default"], plan_schema.DEFAULT_OUTLINE_COLOR)

        # Os valores da decisão 18 da spec, escritos à parte para uma troca de constante não passar calada.
        self.assertEqual(
            (shadow["offset_px_min"], shadow["offset_px_max"], shadow["blur_px_min"], shadow["blur_px_max"]),
            (-100, 100, 0, 50),
        )
        self.assertEqual((shadow["opacity_min"], shadow["opacity_max"], shadow["opacity_default"]), (0.0, 1.0, 0.5))
        self.assertEqual((outline["width_px_min"], outline["width_px_max"]), (1, 30))
        self.assertEqual(shadow["fields"], ["blur_px", "color", "offset_x_px", "offset_y_px", "opacity"])
        self.assertEqual(outline["fields"], ["color", "width_px"])
        self.assertEqual(shadow["required"], ["blur_px", "offset_x_px", "offset_y_px"])
        self.assertEqual(outline["required"], ["width_px"])
        self.assertEqual((shadow["color_default"], outline["color_default"]), ("#000000", "#000000"))
        # Só a camada `text` os aceita: a allowlist das demais não os lista.
        self.assertTrue({"shadow", "outline"} <= plan_schema.TEXT_LAYER_FIELDS)
        self.assertFalse({"shadow", "outline"} & plan_schema.IMAGE_LAYER_FIELDS)
        self.assertFalse({"shadow", "outline"} & plan_schema.VIDEO_LAYER_FIELDS)

    def test_render_exposes_the_quality_presets_from_the_constants(self) -> None:
        """Prova (A14) que `render.quality` é lido das mesmas constantes que o encoder da full usa."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        quality = data["render"]["quality"]

        self.assertEqual(quality["status"], "available")
        self.assertEqual(quality["flag"], "--quality")
        self.assertEqual(quality["presets"], list(QUALITY_CHOICES))
        self.assertEqual(quality["default"], DEFAULT_QUALITY)
        # Só a full recebe a opção; a preview usa sempre o padrão e a escolha fica fora da aprovação.
        self.assertEqual(quality["applies_to"], ["render_full"])
        self.assertEqual(quality["preview"], DEFAULT_QUALITY)
        self.assertIs(quality["in_approval_hash"], False)
        self.assertEqual(quality["fallback"], "gpu_to_cpu_keeps_preset")
        self.assertEqual(quality["envelope"], "video.quality")
        cpu, gpu = quality["parameters"]["cpu"], quality["parameters"]["gpu"]
        self.assertEqual(
            (cpu["encoder"], cpu["preset"], cpu["rate_control"]),
            (CPU_VIDEO_ENCODER, CPU_ENCODER_PRESET, "crf"),
        )
        self.assertEqual(
            (gpu["encoder"], gpu["preset"], gpu["rate_control"], gpu["quality_parameter"]),
            (editor_dependencies.GPU_VIDEO_ENCODER, GPU_ENCODER_PRESET, "vbr", "cq"),
        )
        for name in QUALITY_CHOICES:
            self.assertEqual(cpu["values"][name], QUALITY_PRESETS[name].crf)
            self.assertEqual(gpu["values"][name], QUALITY_PRESETS[name].cq)
            self.assertEqual(gpu["levels"][name], QUALITY_PRESETS[name].nvenc_level)
        # Valores da decisão 20, escritos à parte para uma troca de constante não passar calada.
        self.assertEqual(quality["presets"], ["standard", "high", "max"])
        self.assertEqual(quality["default"], "standard")
        self.assertEqual((cpu["encoder"], cpu["preset"]), ("libx264", "veryfast"))
        self.assertEqual((gpu["encoder"], gpu["preset"]), ("h264_nvenc", "p3"))
        self.assertEqual(cpu["values"], {"standard": 23, "high": 18, "max": 14})
        self.assertEqual(gpu["values"], {"standard": 31, "high": 22, "max": 18})
        self.assertEqual(gpu["levels"], {"standard": None, "high": "5.2", "max": "5.2"})

    def test_formats_expose_the_source_contract_from_the_media_constants(self) -> None:
        """Prova (A13) que contêineres, codecs, perfis e formato de pixel das fontes são os das constantes de `media.py`."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        formats = data["formats"]

        # Lido das constantes que `_validate_probe_payload` consulta, sem lista paralela em `capabilities`.
        self.assertEqual(formats["video"], [suffix.removeprefix(".") for suffix in media.VIDEO_SOURCE_EXTENSIONS])
        self.assertEqual(formats["codecs"]["video"], list(media.SOURCE_VIDEO_CODECS))
        self.assertEqual(
            formats["hevc"],
            {"profiles": list(media.HEVC_PROFILES), "pixel_formats": list(media.HEVC_PIXEL_FORMATS)},
        )
        self.assertEqual(formats["output_pixel_format"], media.OUTPUT_PIXEL_FORMAT)
        self.assertEqual(
            formats["ignored_streams"],
            {
                "codec_types": list(media.IGNORED_STREAM_CODEC_TYPES),
                "dispositions": list(media.IGNORED_STREAM_DISPOSITIONS),
            },
        )
        self.assertEqual(
            formats["audio"], sorted(suffix.removeprefix(".") for suffix in media.PLAN_AUDIO_SOURCE_EXTENSIONS)
        )
        self.assertEqual(
            formats["codecs"]["audio"],
            sorted({codec for codecs in media.SOURCE_AUDIO_CODECS.values() for codec in codecs}),
        )
        # Os valores da decisão 19, escritos à parte para uma troca de constante não passar calada.
        self.assertEqual(formats["video"], ["mp4", "mov"])
        self.assertEqual(formats["codecs"]["video"], ["h264", "hevc"])
        self.assertEqual(formats["codecs"]["audio"], ["aac", "mp3", "pcm_s16le"])
        self.assertEqual(formats["hevc"]["profiles"], ["Main", "Main 10"])
        self.assertEqual(formats["hevc"]["pixel_formats"], ["yuv420p", "yuv420p10le", "yuvj420p"])
        self.assertEqual(formats["output_pixel_format"], "yuv420p")
        self.assertEqual(formats["ignored_streams"], {"codec_types": ["data"], "dispositions": ["attached_pic"]})
        # Todo contêiner anunciado é aceito pela validação, com seu codec de áudio, e `.mkv` não é.
        for suffix in media.VIDEO_SOURCE_EXTENSIONS:
            self.assertIn(suffix, media.SUPPORTED_SOURCE_EXTENSIONS)
            self.assertEqual(media.SOURCE_AUDIO_CODECS[suffix], frozenset({"aac"}))
        self.assertNotIn(".mkv", media.SUPPORTED_SOURCE_EXTENSIONS)
        # Render, proxy e PNG de frame entregam o mesmo formato de 8 bits que o inventário anuncia.
        self.assertEqual(data["render"]["proxy"]["parameters"]["pixel_format"], media.OUTPUT_PIXEL_FORMAT)
        self.assertEqual(FRAME_PIXEL_FORMAT, "rgb24")

    def test_documentation_covers_native_hevc_and_mov_sources(self) -> None:
        """Prova (A13) que a documentação descreve a leitura nativa de HEVC e MOV e não diz mais que eles são recusados."""

        contents = {path: " ".join(path.read_text(encoding="utf-8").split()) for path in DOCUMENTATION_PATHS}
        combined = "\n".join(contents.values())

        for marker in (
            "HEVC",
            "`.mov`",
            "`tmcd`",
            "miniatura anexada",
            "tone mapping",
            "Fontes HEVC e MOV, Phase 5",
            "tests/test_hevc_sources.py",
            "`formats`",
            "`output_pixel_format`",
            *media.HEVC_PROFILES,
            *media.HEVC_PIXEL_FORMATS,
        ):
            self.assertIn(marker, combined)
        # Frases anteriores à T8 que o contrato tornou falsas.
        for stale in (
            "o editor só lê H.264 em MP4",
            "O editor só aceita vídeo H.264 em MP4",
            "`.mov` recebe `PLAN_INVALID`",
            "fontes HEVC ou MOV exigem a conversão",
            "comprovadamente faz o editor recusar a fonte",
            "formats.codecs.video: [\"h264\"]",
        ):
            self.assertNotIn(stale, combined)

    def test_documentation_covers_the_quality_presets(self) -> None:
        """Prova (A14) que a documentação ensina `--quality`, a tabela medida e não diz mais que o encoder não é configurável."""

        contents = {path: " ".join(path.read_text(encoding="utf-8").split()) for path in DOCUMENTATION_PATHS}
        combined = "\n".join(contents.values())

        markers = [
            "--quality",
            "render.quality",
            "video.quality",
            "Qualidade da full, Phase 5",
            "tests/test_render_quality.py",
            "fora do hash",
            "SSIM",
        ]
        for name in QUALITY_CHOICES:
            markers.append(f"`{name}`")
            markers.append(f"crf {QUALITY_PRESETS[name].crf}")
            markers.append(f"cq {QUALITY_PRESETS[name].cq}")
        for marker in markers:
            self.assertIn(marker, combined)
        # A skill e o guia de entrega ensinam a opção e citam o custo medido rotulado como orientação. Desde a 2.18.0 a
        # qualidade da full mora na referência de entrega da skill (`references/entrega.md`), que o núcleo manda ler.
        entrega = next(path for path in DOCUMENTATION_PATHS if path.name == "entrega.md")
        self.assertIn("references/entrega.md", contents[DOCUMENTATION_PATHS[0]])
        for path in (entrega, DOCUMENTATION_PATHS[2]):
            for marker in ("--quality", "orientação", "SSIM", "ffprobe"):
                self.assertIn(marker, contents[path], f"{path.name}: {marker}")
        # Frases anteriores à T9 que o contrato tornou falsas.
        for stale in (
            "Esses encoders não têm perfil de qualidade configurável",
            "permitir seleção de encoder ou perfil de qualidade somente quando o MVP precisar operar em hosts sem libx264 ou expor presets",
        ):
            self.assertNotIn(stale, combined)

    def test_documentation_describes_only_the_v2_contract(self) -> None:
        """Impede que a descoberta e o fluxo do agente voltem a documentar o contrato antigo."""

        contents = {path: path.read_text(encoding="utf-8") for path in DOCUMENTATION_PATHS}
        combined = "\n".join(contents.values())

        for marker in (
            "schema v2",
            "editor init",
            "cuts",
            "layers",
            "J/L",
            "0.5",
            "4.0",
            "PNG",
            "WebP",
            "100 MiB",
            "8.192",
            "9:16",
            "1:1",
            "4:5",
            "reframe",
            "keyframes",
            "upscale",
            "linha de comando",
        ):
            self.assertIn(marker, combined)

        # Phase 5: as dimensões de full e preview de cada proporção fixa aparecem na documentação,
        # lidas das mesmas constantes que o inventário expõe.
        for sizes in plan_schema.FIXED_CANVAS_DIMENSIONS.values():
            for width, height in (sizes["full"], sizes["preview"]):
                self.assertIn(f"{width}x{height}", combined)
        self.assertIn(f"{plan_schema.MAX_REFRAME_KEYFRAMES} keyframes", combined)
        # Phase 5, A12: sombra e contorno do texto (campos, faixas lidas das constantes e a limitação que resta).
        for marker in (
            "layers[].shadow",
            "layers[].outline",
            "offset_x_px",
            "offset_y_px",
            "blur_px",
            "width_px",
            f"de {plan_schema.SHADOW_OFFSET_MIN} a {plan_schema.SHADOW_OFFSET_MAX}",
            f"de {plan_schema.SHADOW_BLUR_MIN} a {plan_schema.SHADOW_BLUR_MAX}",
            f"de {plan_schema.OUTLINE_WIDTH_MIN} a {plan_schema.OUTLINE_WIDTH_MAX}",
            "caixa de fundo",
        ):
            self.assertIn(marker, combined)

        for path, content in contents.items():
            self.assertNotIn('"schema_version": 1', content, str(path))
            self.assertNotIn('"overlays"', content, str(path))

        self.assertNotIn("não possui `editor init`", combined)
        self.assertNotIn("`editor init` ainda não existe", combined)
        self.assertNotIn("subcomandos de mídia ainda não existem", combined)
        self.assertNotIn("zoom/movimento, inserções em camada e cortes J/L", combined)
        # Afirmações anteriores à phase 5 que o contrato atual tornou falsas.
        for stale in (
            "saída sempre 16:9",
            "saída é sempre 16:9",
            "não existe entregável 9:16",
            "`size_px` não é escalado entre preview e full",
            "não escala entre preview e full",
            "`-/filter_complex`, teto de 32.767 caracteres",
            # A12 (T7): a camada de texto ganhou `shadow` e `outline`; só a caixa de fundo continua ausente.
            "a camada de texto não tem sombra",
            "texto sem sombra nem contorno",
            "o texto não tem sombra",
            "O editor não tem sombra",
            "sem sombra nem contorno",
            "não tem sombra, contorno nem fundo",
            "Fora do contrato: sombra e contorno de texto",
        ):
            self.assertNotIn(stale, combined)

    def test_a13_audio_tracks_are_listed_with_fields_roles_limits_and_gain_range_read_from_the_schema(self) -> None:
        """A13 (phase 17): `plan.audio_tracks` lista campos, roles, tetos de trilhas e pontos e a faixa de ganho das constantes."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        tracks = data["plan"]["audio_tracks"]

        self.assertEqual(tracks["field"], "audio_tracks")
        self.assertEqual(tracks["item_fields"], sorted(plan_schema.AUDIO_TRACK_FIELDS))
        self.assertEqual(tracks["item_fields"], [
            "end_s", "fade_in_s", "fade_out_s", "gain_db", "gain_points", "in_s", "loop", "role", "source_id", "start_s",
        ])
        self.assertEqual(tracks["required_fields"], ["end_s", "role", "source_id", "start_s"])
        self.assertEqual(tracks["roles"], list(plan_schema.AUDIO_TRACK_ROLES))
        self.assertEqual(tracks["roles"], ["voice", "music", "effect"])
        self.assertEqual((tracks["max_tracks"], tracks["max_gain_points"]), (32, 64))
        self.assertEqual((tracks["gain_db_min"], tracks["gain_db_max"]), (-60.0, 12.0))
        self.assertEqual(tracks["gain_point_fields"], sorted(plan_schema.GAIN_POINT_FIELDS))
        self.assertEqual(data["limits"]["max_audio_tracks"], plan_schema.MAX_AUDIO_TRACKS)
        self.assertEqual(data["limits"]["max_audio_track_gain_points"], plan_schema.MAX_AUDIO_TRACK_GAIN_POINTS)

    def test_a10_cuts_crossfade_is_described_with_default_false_and_the_equal_power_curve(self) -> None:
        """A10 (phase 18): `plan.cuts.crossfade` descreve o campo booleano, o padrão `false`, a curva equal-power e o campo da allowlist."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        cuts = data["plan"]["cuts"]
        self.assertIn("crossfade", plan_schema.CUT_FIELDS)
        crossfade = cuts["crossfade"]
        self.assertEqual(crossfade["field"], "cuts[].crossfade")
        self.assertEqual(crossfade["type"], "boolean")
        self.assertIs(crossfade["default"], False)
        self.assertEqual(crossfade["curve"], "equal_power")
        self.assertEqual(crossfade["duration"], "cut_duration_s")
        self.assertEqual(crossfade["applies_to"], sorted(plan_schema.CUT_TYPES))

    def test_a13_ducking_is_described_with_ranges_defaults_voice_music_analysis_and_errors(self) -> None:
        """A13 (phase 19): `plan.audio_processing.ducking` traz faixas, padrões, voz e música, análise exigida e erros, lidos das constantes."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        ducking = data["plan"]["audio_processing"]["ducking"]
        self.assertEqual(ducking["status"], "available")
        self.assertEqual(ducking["field"], "audio_processing.ducking")
        self.assertEqual(ducking["fields"], sorted(plan_schema.DUCKING_FIELDS))
        self.assertEqual(ducking["ranges"], {name: list(bounds) for name, bounds in plan_schema.DUCKING_RANGES.items()})
        self.assertEqual(ducking["defaults"], {"reduction_db": -12.0, "attack_s": 0.1, "release_s": 0.6})
        self.assertEqual(ducking["reduced"], ["audio_tracks[].role=music"])
        self.assertIn("audio_tracks[].role=voice", ducking["voice"])
        self.assertEqual(ducking["speech"]["silence_threshold_dbfs"], -45)
        self.assertEqual(ducking["speech"]["silence_min_duration_s"], 0.3)
        self.assertEqual(ducking["speech"]["max_fragments"], 20_000)
        self.assertEqual(ducking["errors"][:3], ["ANALYSIS_REQUIRED", "ANALYSIS_STALE", "ANALYSIS_INVALID"])
        self.assertIs(ducking["validate_reads_analysis"], False)

    def test_version_is_2_13_0_in_the_package_metadata_and_in_the_cli(self) -> None:
        """Versão minor vigente igual no pacote, CLI e inventário: 2.26.0 (tela cheia do palco e plano 9:16 com o palco à direita; antes, 2.25.0, full em trechos paralelos)."""

        metadata = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(metadata["project"]["version"], "2.26.0")
        self.assertEqual(CLI_VERSION, "2.26.0")
        self.assertEqual(metadata["project"]["version"], CLI_VERSION)
        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        self.assertEqual(data["cli_version"], CLI_VERSION)

    def test_cuts_suggest_is_listed_with_the_parameters_read_from_the_cuts_module(self) -> None:
        """A13: `cuts_suggest` declara `workdir` e `source_id` como obrigatórios e janela e regra de pausas como opcionais, com padrões e faixas lidos de `analysis/cuts.py`."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        cuts = data["operations"]["cuts_suggest"]
        self.assertEqual(cuts["command"], "cuts suggest")
        self.assertEqual(cuts["required"], ["workdir", "source_id"])
        self.assertEqual(
            cuts["optional"],
            ["start_s", "end_s", "min_pause_s", "pad_before_s", "pad_after_s", "max_pause_keep_s", "min_keep_s"],
        )
        for name, default, bounds in (
            ("min_pause_s", cuts_module.CUTS_MIN_PAUSE_DEFAULT_S, cuts_module.CUTS_MIN_PAUSE_RANGE_S),
            ("pad_before_s", cuts_module.CUTS_PAD_BEFORE_DEFAULT_S, cuts_module.CUTS_PAD_BEFORE_RANGE_S),
            ("pad_after_s", cuts_module.CUTS_PAD_AFTER_DEFAULT_S, cuts_module.CUTS_PAD_AFTER_RANGE_S),
            ("max_pause_keep_s", cuts_module.CUTS_MAX_PAUSE_KEEP_DEFAULT_S, cuts_module.CUTS_MAX_PAUSE_KEEP_RANGE_S),
            ("min_keep_s", cuts_module.CUTS_MIN_KEEP_DEFAULT_S, cuts_module.CUTS_MIN_KEEP_RANGE_S),
        ):
            self.assertEqual(cuts[name], {"default": default, "min": bounds[0], "max": bounds[1]})
        self.assertEqual(cuts["fillers"], {"language": "pt", "words": sorted(cuts_module.CUTS_FILLERS_PT)})
        self.assertFalse(cuts["writes_files"])
        self.assertEqual(data["operations"]["captions_suggest"]["status"], "available")

    def test_profile_declares_letterbox_grain_and_vignette_from_the_schema_constants(self) -> None:
        """A11: `capabilities` expõe os três campos do acabamento e o aviso de faixa, lidos de `plan/schema.py`."""

        with workspace_tempdir() as root:
            profile = collect_capabilities(root)["plan"]["profile"]
        self.assertEqual(profile["letterbox"]["values"], [plan_schema.LETTERBOX_ASPECT_RATIO])
        self.assertEqual(profile["letterbox"]["applies_to"], [plan_schema.LANDSCAPE_ASPECT_RATIO])
        self.assertAlmostEqual(profile["letterbox"]["band_fraction"], plan_schema.LETTERBOX_BAND_FRACTION, places=4)
        self.assertEqual(profile["letterbox"]["warning"]["envelope"], "profile.letterbox_warnings")
        self.assertIs(profile["letterbox"]["warning"]["blocks_render"], False)
        self.assertEqual((profile["grain"]["min"], profile["grain"]["max"]), (plan_schema.GRAIN_MIN, plan_schema.GRAIN_MAX))
        self.assertEqual(profile["grain"]["seed"], plan_schema.GRAIN_SEED)
        self.assertEqual(profile["grain"]["mode"], "static")
        self.assertEqual(
            (profile["vignette"]["min"], profile["vignette"]["max"]),
            (plan_schema.VIGNETTE_MIN, plan_schema.VIGNETTE_MAX),
        )
        self.assertAlmostEqual(profile["vignette"]["max_angle_rad"], plan_schema.VIGNETTE_MAX_ANGLE_RAD, places=6)
        for name in ("letterbox", "grain", "vignette"):
            self.assertIn(name, plan_schema.PROFILE_FIELDS)
            self.assertEqual(profile[name]["field"], f"profile.{name}")

    def test_review_capabilities_describe_temporary_media_and_shared_limits(self) -> None:
        """A12 e A14: inventário separa revisão temporária, processos legados e proxies explícitos."""
        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        ui = data["operations"]["ui"]
        review = ui["review"]
        self.assertEqual(review["window_seconds"], ui_review.REVIEW_WINDOW_SECONDS)
        self.assertEqual(review["window_seconds"], 5)
        self.assertEqual(review["default_resolution"], "1/2")
        self.assertEqual(review["cache_directory"], f".tmp/{ui_review.CACHE_DIRECTORY}")
        self.assertTrue(review["temporary"])
        # Phase 9, passo 5 (spec, decisão 1 e A2): o preparo deixou de ser "cursor e no máximo uma janela adiante" e passou a
        # ser a pré-carga do episódio inteiro em volta do cursor; a asserção anterior descrevia o contrato da phase 8.
        self.assertEqual(review["preparation"], "episode_preload_around_cursor")
        # Decisão 4 (phase 9) substitui a retenção até o último vínculo da phase 8 (UI-CACHE-01).
        self.assertEqual(review["retention"], "persistent_content_keyed")
        # Phase 9, passo 6 (A8 e A9): teto por trabalho do cache e ordem do descarte, lidos das constantes do produto.
        ceiling = review["cache_ceiling"]
        self.assertEqual(ceiling["bytes"], ui_limits.REVIEW_CACHE_CEILING_BYTES)
        self.assertEqual(ceiling["bytes"], 30 * 1024 ** 3, "valor inicial da spec (30 GB, no sentido do Explorer do Windows)")
        self.assertEqual(ceiling["scope"], "workdir")
        self.assertEqual(ceiling["counts"], ["published_derivatives", "in_preparation", "quarantine", "marker", "manifest"])
        self.assertEqual(ceiling["applied"], "after_each_published_derivative")
        self.assertEqual(ceiling["discard_order"], list(ui_review.CEILING_DISCARD_ORDER))
        # Passo 8b (assertiva alterada de propósito): o áudio contínuo do episódio virou derivado do cache e o teto o descarta
        # (só o que nenhuma versão exibida usa) depois das janelas e antes dos proxies; antes a ordem só tinha dois grupos.
        # Phase 15 (D5): o ganho de normalização entra no fim da ordem do teto (só o que nenhuma versão exibida usa).
        self.assertEqual(ceiling["discard_order"], ["unused_windows", "unused_audio", "unused_proxies", "unused_gains"])
        # N3 do checkpoint do passo 6 (assertiva alterada de propósito): a janela que `video()` acaba de devolver, protegida por
        # `SERVED_WINDOW_GRACE_S` até o servidor abri-la, também nunca é descartada e a lista não a citava.
        self.assertEqual(ceiling["never_discarded"], ["displayed_version", "being_read", "just_published",
                                                      "just_returned_window", "ceded_source", "not_proven_own"])
        self.assertEqual(ceiling["above_ceiling"], "kept_when_only_the_displayed_version_remains")
        pressure = review["disk_pressure"]
        self.assertEqual(pressure["discard_order"], list(ui_review.PRESSURE_DISCARD_ORDER))
        self.assertEqual(pressure["never_discarded"], ["being_read", "just_returned_window", "ceded_source",
                                                       "not_proven_own"])
        self.assertEqual(review["served_window_grace_s"], ui_review.SERVED_WINDOW_GRACE_S)
        self.assertEqual(review["served_window_grace_s"], 10.0)
        self.assertEqual(pressure["nothing_discardable"], "safe_error_without_partial_derivative")
        self.assertIn("teto", review["retention_note"], "a nota de retenção ainda diz que só a pressão de disco descarta")
        self.assertEqual(review["cache_key"], "window_content")
        # Passo 8b (assertiva alterada de propósito): P21 substitui a P11, o áudio contínuo deixou de ser gerado só a partir do
        # cursor e passou a ser persistido no cache (`audio_cache`), entregue do disco de qualquer ponto.
        self.assertIs(review["audio_cached"], True)
        audio_cache = review["audio_cache"]
        self.assertEqual(audio_cache["preroll_packets"], ui_limits.REVIEW_AUDIO_PREROLL_PACKETS)
        self.assertEqual(audio_cache["priming"], "single")
        self.assertEqual(audio_cache["served_from"], "disk_any_point_without_ffmpeg")
        self.assertEqual(audio_cache["generated_by"], "preload_second_background_slot")
        self.assertIn("video_only_changes", audio_cache["key_ignores"])
        self.assertIs(audio_cache["counted_in_ceiling"], True)
        self.assertEqual(audio_cache["removed_by"], "ui clean")
        self.assertEqual(audio_cache["fallback"], "cursor_stream_while_not_ready_or_not_intact")
        self.assertEqual(audio_cache["past_last_packet"], "204")
        # Os grupos de descarte que o inventário cita são os que as duas ordens do produto de fato contêm.
        self.assertTrue(set(audio_cache["discard_groups"]) <= set(ui_review.PRESSURE_DISCARD_ORDER))
        self.assertTrue({"unused_audio"} <= set(ui_review.CEILING_DISCARD_ORDER))
        # Os cabeçalhos citados são os que a rota de fato envia (conferidos contra o fonte do servidor).
        server_source = (PROJECT_ROOT / "src" / "editor" / "ui" / "server.py").read_text(encoding="utf-8")
        for header in audio_cache["headers"]:
            self.assertIn(header, server_source, header)
        self.assertEqual(review["preload"]["slots"]["second_background_slot"], "continuous_audio")
        self.assertIn("audio", review["retention_note"])
        self.assertEqual(review["legacy_cache"], "discarded_if_provably_own_else_refused")
        self.assertEqual(review["video"], "fragmented_mp4_windows")
        self.assertEqual(review["audio"], "continuous_fragmented_mp4")
        self.assertTrue(review["automatic_proxy"])
        self.assertEqual(review["proxy_full"], "originals")
        self.assertEqual(review["legacy_proxy_without_checksum"], "original")
        # A4 (phase 9): falta de vaga, pedido abandonado e prioridade do cursor, lidos das constantes do manager.
        slots = review["slots"]
        self.assertEqual(slots["per_session"], ui_limits.MAX_PROCESSES_PER_SESSION)
        self.assertEqual(slots["background_without_slot"], "waits_in_queue_without_error")
        self.assertEqual(slots["background_preempted_by_cursor"], "returns_to_queue")
        self.assertIs(slots["background_yields_to_cursor"], True)
        self.assertEqual(slots["abandoned_request"], "releases_slot")
        self.assertEqual(slots["cursor_without_slot_wait_s"], ui_review.FOREGROUND_SLOT_WAIT_S)
        # Phase 9, passo 5 (A2, A3 e A18): a pré-carga e a rota de estado, lidas das constantes do produto.
        preload = review["preload"]
        self.assertEqual(preload["scope"], "whole_episode")
        self.assertEqual(preload["order"], ["cursor", "following", "previous_near", "rest"])
        self.assertEqual((preload["following_windows"], preload["previous_windows"]),
                         (ui_limits.PRELOAD_AHEAD_WINDOWS, ui_limits.PRELOAD_BEHIND_WINDOWS))
        self.assertIs(preload["paused_without_page"], True)
        self.assertNotIn("disable_env", preload, "a chave interna da pré-carga não faz parte do inventário público")
        self.assertNotIn(ui_limits.PRELOAD_ENV, json.dumps(data), "o nome da variável interna não aparece no inventário")
        self.assertIs(preload["never_delays_play"], True)
        self.assertEqual(preload["slots"]["kind"], "secondary_only")
        self.assertEqual(preload["slots"]["background_slots"], ui_limits.PRELOAD_BACKGROUND_SLOTS)
        self.assertEqual(preload["slots"]["background_slots"] + preload["slots"]["reserved_for_cursor"],
                         ui_limits.MAX_PROCESSES_PER_SESSION, "o fundo nunca usa as três vagas da sessão")
        self.assertEqual(preload["proxy_order"], "first_use_from_cursor")
        self.assertEqual(preload["process_priority"], {"platform": "windows", "background": "below_normal",
                                                       "cursor": "normal", "job_adopted_by_cursor": "normal"})
        self.assertEqual((preload["tick_s"], preload["idle_tick_s"], preload["failed_window_retry_s"]),
                         (ui_limits.PRELOAD_TICK_S, ui_limits.PRELOAD_IDLE_TICK_S, ui_limits.PRELOAD_RETRY_S))
        route = next(item for item in ui_server.ROUTES if item.path == preload["status"]["route"])
        self.assertEqual((route.methods, list(route.query)), (("GET",), preload["status"]["query"]),
                         "o inventário descreve a rota que o servidor de fato expõe")
        self.assertIs(preload["status"]["creates_derivatives"], False)
        # Phase 9, passo 4: entrega progressiva da janela do cursor (A19), valores das constantes do produto.
        delivery = review["delivery"]
        self.assertEqual(delivery["cursor_window"], "progressive_chunked")
        self.assertEqual(delivery["cursor_window_requires"], "http_1_1")
        self.assertEqual(delivery["headers_after"], "initialization_and_first_fragment")
        self.assertEqual(delivery["codec_source"], "initialization_segment")
        self.assertEqual(delivery["publication"], "after_validation")
        self.assertEqual(delivery["failure_after_first_fragment"], "response_interrupted_without_terminator")
        self.assertEqual(delivery["browser_on_interruption"], "discards_partial_and_requests_again")
        for complete in ("ahead_window", "cached_window", "http_1_0"):
            self.assertEqual(delivery[complete], "complete_with_content_length")
        # GPU da revisão (A21): NVDEC onde igual à CPU, NVENC no proxy automático, uma detecção por servidor.
        gpu = review["gpu"]
        self.assertEqual(gpu["detection"], "once_per_server")
        self.assertEqual(gpu["after_failure_pause_s"], ui_review.GPU_COOLDOWN_S)
        self.assertEqual(gpu["window_decode"], {"decoder": "nvdec", "when": "provably_equal_to_cpu",
                                                "hevc_10_bit": "fractions_only", "h264_10_bit": "cpu",
                                                "fallback": "cpu"})
        self.assertEqual(gpu["automatic_proxy"]["pipeline"], "nvdec_scale_cuda_nvenc")
        self.assertEqual(gpu["automatic_proxy"]["encoder"], proxy_module.PROXY_GPU_ENCODER)
        self.assertEqual(gpu["automatic_proxy"]["preset"], proxy_module.PROXY_GPU_PRESET)
        self.assertEqual(gpu["automatic_proxy"]["cq"], proxy_module.PROXY_GPU_CQ)
        self.assertEqual(gpu["automatic_proxy"]["fallback"], "libx264")
        self.assertEqual(gpu["automatic_proxy"]["alpha"], {"encoder": "prores_ks", "profile": "4444",
                                                           "pixel_format": "yuva444p10le", "decode": "cpu"})
        self.assertEqual(gpu["automatic_proxy"]["parallel"], {"gpu": ui_review.AUTO_PROXY_PARALLEL_GPU,
                                                              "cpu": ui_review.AUTO_PROXY_PARALLEL_CPU})
        self.assertEqual(gpu["legacy_stream_and_frame"], "cpu")
        self.assertEqual(gpu["proxy_build_command"], "cpu")
        self.assertEqual(ui["limits"]["ffmpeg_kinds"], list(ui_limits.PROCESS_KINDS))
        self.assertEqual(ui["limits"]["review_ffmpeg_kinds"], ["review-video-*", "review-audio-*", "review-proxy-*"])
        self.assertEqual((ui["limits"]["sessions"], ui["limits"]["ffmpeg_per_session"],
                          ui["limits"]["session_active_s"]), (2, 3, 120.0))
        self.assertFalse(data["render"]["proxy"]["automatic_build"])

    def test_ui_operation_exposes_the_contract_from_the_constants(self) -> None:
        """A11 (phase 7): `operations.ui` é lido das constantes que o servidor e o núcleo ao vivo usam."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        interface = data["operations"]["ui"]

        self.assertEqual(interface["status"], data["operations"]["render_preview"]["status"])
        self.assertEqual(interface["requires"], data["operations"]["render_full"]["requires"])
        # Comandos e estados públicos (`ui start` e `ui stop`), sem a URL com o token no inventário.
        start, stop = interface["commands"]["start"], interface["commands"]["stop"]
        self.assertEqual((start["command"], stop["command"]), ("ui start", "ui stop"))
        self.assertEqual((start["required"], start["optional"]), ([], ["workdir", "no_open"]))
        self.assertEqual((stop["required"], stop["optional"]), ([], ["workdir"]))
        self.assertEqual(start["states"], ["started", "running"])
        self.assertEqual(stop["states"], ["stopped", "not_running"])
        self.assertEqual(start["envelope_fields"], ["state", "url", "pid", "port"])
        self.assertEqual(stop["envelope_fields"], ["state"])
        self.assertTrue(start["reuses_running_instance"])
        self.assertTrue(stop["terminates_ffmpeg_children"])
        # Phase 10, passo 5b (E9): sem registro, os dois comandos acham o servidor vivo pela posse e só agem com a identidade provada.
        self.assertIs(start["retires_orphan_without_registry"], True)
        self.assertIs(stop["works_without_registry"], True)
        # Endereço, sessão, processos e prazos vêm de `ui/limits.py`.
        self.assertEqual(interface["host"], ui_limits.HOST)
        self.assertEqual(interface["instance"]["registry"], f".tmp/{ui_limits.REGISTRY_NAME}")
        self.assertEqual(interface["instance"]["start_timeout_s"], ui_limits.START_TIMEOUT_S)
        self.assertEqual(interface["instance"]["stop_timeout_s"], ui_limits.STOP_TIMEOUT_S)
        # Phase 15 (A14 a A16, D6): o log de diagnóstico do servidor entra no inventário com o nome e o teto do produto.
        diagnostic = interface["instance"]["diagnostic_log"]
        self.assertEqual(diagnostic["file"], f".tmp/{ui_limits.SERVER_LOG_NAME}")
        self.assertEqual(diagnostic["previous_generation"], f".tmp/{ui_limits.SERVER_LOG_NAME}.1")
        self.assertEqual(diagnostic["ceiling_bytes"], ui_limits.SERVER_LOG_CEILING_BYTES)
        self.assertEqual(diagnostic["ceiling_bytes"], 1024 * 1024, "valor da spec (1 MiB)")
        self.assertEqual(diagnostic["max_total_bytes"], 2 * ui_limits.SERVER_LOG_CEILING_BYTES)
        # A rotação só troca nomes dentro de `.tmp` preso por handle; ela não apaga nada, e o inventário não promete o contrário.
        self.assertNotIn("rotation_deletes_only", diagnostic)
        self.assertIn("pinned_by_handle", diagnostic["rotation_scope"])
        self.assertEqual(diagnostic["interrupted_window_line"], ["stage", "ffmpeg_exit_code", "reason"])
        # Decisão do humano: só os quatro motivos da D7, sem `outro`.
        self.assertEqual(diagnostic["reasons"], ["saida_ffmpeg", "preempcao", "abandono", "validacao_publicacao"])
        limits = interface["limits"]
        self.assertEqual(limits["sessions"], ui_limits.SESSION_LIMIT)
        self.assertEqual(limits["session_active_s"], ui_limits.SESSION_ACTIVE_S)
        self.assertEqual(limits["ffmpeg_per_session"], ui_limits.MAX_PROCESSES_PER_SESSION)
        self.assertEqual(limits["ffmpeg_kinds"], list(ui_limits.PROCESS_KINDS))
        self.assertEqual(limits["idle_timeout_s"], ui_limits.IDLE_TIMEOUT_S)
        self.assertEqual(limits["query_max_bytes"], ui_limits.QUERY_MAX_BYTES)
        self.assertEqual(limits["body_max_bytes"], ui_limits.BODY_MAX_BYTES)
        security = interface["security"]
        self.assertEqual(security["token_bytes"], ui_limits.TOKEN_BYTES)
        self.assertEqual(security["cookie_prefix"], ui_limits.COOKIE_PREFIX)
        self.assertEqual(security["content_security_policy"], ui_limits.CONTENT_SECURITY_POLICY)
        self.assertEqual(security["referrer_policy"], ui_limits.REFERRER_POLICY)
        self.assertTrue(security["origin_required_on_post"])
        # Resoluções e stream vêm de `render/live.py`.
        resolutions = interface["resolutions"]
        self.assertEqual(resolutions["allowed"], list(live.RESOLUTIONS))
        self.assertEqual(resolutions["divisors"], dict(live.RESOLUTION_DIVISORS))
        self.assertEqual(resolutions["reads"], {"full": "originals", "fractions": "valid_proxy_else_original"})
        self.assertIs(resolutions["builds_proxy"], True)
        stream = interface["stream"]
        self.assertEqual(stream["movflags"], live.LIVE_MOVFLAGS)
        self.assertEqual(
            stream["video"],
            {
                "encoder": live.LIVE_VIDEO_ENCODER,
                "preset": live.LIVE_VIDEO_PRESET,
                "tune": live.LIVE_VIDEO_TUNE,
                "crf": live.LIVE_VIDEO_CRF,
                "keyframe_interval_s": live.LIVE_KEYFRAME_INTERVAL_S,
            },
        )
        self.assertEqual(stream["audio"], {"codec": "aac", "bitrate": live.LIVE_AUDIO_BITRATE})
        self.assertEqual(stream["first_byte_timeout_s"], ui_limits.STREAM_FIRST_BYTE_TIMEOUT_S)
        self.assertEqual(stream["stall_timeout_s"], ui_limits.STREAM_STALL_TIMEOUT_S)
        self.assertEqual(
            interface["scrub"],
            {"format": "jpeg", "quality": live.SCRUB_JPEG_QUALITY, "timeout_s": live.SCRUB_TIMEOUT_S},
        )
        self.assertEqual(
            interface["source_mode"],
            {"kinds": list(live.SOURCE_VIEW_KINDS), "max_side_full_px": live.SOURCE_MAX_SIDE, "canvas": "source"},
        )
        # Desde a 2.20.0 (P7) a revisão grava também o texto de uma legenda do plano exibido; mídia temporária é descrita em `review`.
        self.assertIs(interface["read_only"], False)
        self.assertEqual(interface["writes"], ["approval.json", "plan.json"])
        self.assertEqual(interface["caption_edit"]["route"], "/api/captions/text")
        self.assertEqual(interface["review"]["preload"]["status"]["returns"][-4:],
                         ["measuring", "measuring_progress", "gain_provisional", "audio_gain_db"])
        self.assertIn("/api/captions/text", [route.path for route in ui_server.ROUTES])
        self.assertEqual(interface["caption_edit"]["writes_only"], "captions.items[].text of the displayed plan")
        self.assertEqual(interface["caption_edit"]["max_text_chars"], plan_schema.MAX_CAPTION_TEXT_CHARS)
        self.assertEqual(interface["caption_edit"]["conflict"], "PLAN_CHANGED")
        self.assertIs(interface["caption_edit"]["agent_must_reread_plan"], True)
        # Valores da spec escritos à parte, para uma troca de constante não passar calada.
        self.assertEqual(interface["host"], "127.0.0.1")
        self.assertEqual(resolutions["allowed"], ["full", "1/2", "1/3", "1/4"])
        self.assertEqual((limits["sessions"], limits["ffmpeg_per_session"], limits["idle_timeout_s"]), (2, 3, 7200))
        self.assertEqual(limits["ffmpeg_kinds"], ["stream", "source", "frame"])
        self.assertEqual(limits["session_active_s"], 120.0)
        self.assertEqual(security["token_bytes"], 32)
        self.assertEqual(security["cookie_attributes"], ["HttpOnly", "SameSite=Strict", "Path=/"])
        self.assertIn("frame-ancestors 'none'", security["content_security_policy"])
        # As limitações com `ponytail:` conhecidas da interface seguem no inventário.
        self.assertTrue(any("Range" in item for item in interface["limitations"]))
        self.assertTrue(any(item.startswith("ponytail:") for item in interface["limitations"]))

    def test_ui_clean_command_and_the_lifecycle_lock_are_described_from_the_code(self) -> None:
        """A10 a A12 (phase 9, passo 7): `operations.ui` lista `ui clean`, os códigos próprios dele e a trava de ciclo de vida."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        interface = data["operations"]["ui"]
        clean = interface["commands"]["clean"]
        self.assertEqual((clean["command"], clean["required"], clean["optional"]), ("ui clean", [], ["workdir"]))
        self.assertEqual(clean["states"], ["cleaned", "empty"])
        self.assertEqual(clean["envelope_fields"], ["state", "files", "bytes", "preserved"])
        self.assertEqual(clean["removes"], f".tmp/{ui_review.CACHE_DIRECTORY}")
        # A15 (phase 11): `plans/` nunca é tocado; o aviso `unreadable_plans` só existe com plano ilegível.
        self.assertEqual(clean["never_touches"],
                         ["sources", "plan.json", "plans/", "approval.json", "preview.mp4", "full.mp4", "proxy/"])
        self.assertEqual(clean["envelope_fields_when_present"], ["unreadable_plans"])
        self.assertEqual(clean["protects_sources_of"], ["plan.json", "plans/<name>/plan.json"])
        self.assertIn("UI_CLEAN_UNSAFE", clean["errors"])
        self.assertIs(clean["requires_interface_stopped"], True)
        # A12 (correção do checkpoint): viva é a instância que responde OU a posse do servidor, que independe do registro.
        self.assertEqual(clean["interface_alive_when"], ["registered_instance_answers", "server_presence_held"])
        self.assertEqual(clean["shares_lifecycle_lock_with"], ["ui start"])
        self.assertEqual(clean["unproven_entries"], {"quarantined_files": "preserved_and_counted",
                                                     "anything_else": "refused_without_deleting"})
        # Os códigos são os do código (`CLEAN_ERROR_CODES`), mais o do trabalho e o de argumento, que o `ui clean` também devolve.
        self.assertEqual(clean["errors"], ["WORKDIR_INVALID", *ui_instance.CLEAN_ERROR_CODES, "ARGUMENT_INVALID"])
        self.assertEqual(clean["errors"][1:-1],
                         ["UI_CLEAN_RUNNING", "UI_CLEAN_BUSY", "UI_CLEAN_UNSAFE", "UI_CLEAN_NOT_OWNED", "UI_CLEAN_FAILED"])
        self.assertNotIn("PLAYBACK_FAILED", clean["errors"], "o `ui clean` não pode devolver o erro de reprodução")
        lock = interface["instance"]["lifecycle_lock"]
        self.assertEqual(lock["file"], f".tmp/{ui_instance.LIFECYCLE_LOCK_NAME}")
        self.assertEqual(lock["file"], ".tmp/.ui-lifecycle.lock")
        self.assertEqual(lock["shared_by"], ["ui start", "ui clean"])
        self.assertEqual(lock["orphan"], "recovered_when_the_holder_pid_is_gone")
        self.assertEqual(lock["start_waits_s"], ui_limits.START_TIMEOUT_S + ui_limits.STOP_TIMEOUT_S)
        self.assertEqual(lock["clean_waits_s"], 0)
        self.assertEqual(lock["interrupted_recovery_leftover"], "swept_by_exact_name_on_the_next_lock")
        presence = interface["instance"]["presence"]
        self.assertEqual((presence["held_by"], presence["mechanism"], presence["platform"], presence["scope"]),
                         ("server_process", "named_kernel_mutex", "windows", "login_session"))
        self.assertEqual(presence["name"],
                         f"{ui_instance.PRESENCE_PREFIX}<sha256 of the workdir identity, {ui_instance.PRESENCE_HEX_CHARS} hex>")
        self.assertEqual((presence["identity"], presence["survives_rename_in_same_volume"], presence["other_volume"]),
                         ("volume_serial_and_file_index", True, "not_matched"))
        self.assertEqual(ui_instance.PRESENCE_PREFIX, "Local\\editor-ui-")
        self.assertEqual(presence["released"], "when_the_process_ends")
        self.assertIs(presence["opens_nothing_in_the_workdir"], True)
        self.assertEqual((presence["posix"]["mechanism"], presence["posix"]["data"], presence["posix"]["released"]),
                         ("flock_on_private_user_file", "same_file_read_only_while_locked", "when_the_process_ends"))
        # Phase 10, passo 5b (E9): `ui stop` e `ui start` também consultam a posse; o mapeamento leva pid, porta e identidade, sem o token.
        self.assertEqual(presence["consulted_by"], ["ui start", "ui stop", "ui clean"])
        data_mapping = presence["data"]
        self.assertEqual(data_mapping["mechanism"], "named_file_mapping")
        self.assertEqual(data_mapping["name"],
                         f"{ui_instance.PRESENCE_PREFIX}<sha256 of the workdir identity, {ui_instance.PRESENCE_HEX_CHARS} hex>"
                         f"{ui_instance.PRESENCE_DATA_SUFFIX}")
        self.assertEqual(ui_instance.PRESENCE_DATA_SUFFIX, "-data")
        self.assertEqual(data_mapping["fields"], ["pid", "port", "instance_id"])
        self.assertIs(data_mapping["carries_token"], False)
        self.assertNotIn("token", data_mapping["fields"])
        self.assertEqual(data_mapping["consulted_by"], ["ui start", "ui stop"])
        self.assertEqual(data_mapping["terminates_only_after"], "probe_confirms_identity_and_pid")
        self.assertEqual(data_mapping["held_without_proof"], "refused_without_terminating")
        self.assertIn("ui clean", interface["review"]["retention_note"])
        self.assertFalse(any("ui start simultâneo" in item for item in interface["limitations"]),
                         "a limitação do ui start simultâneo deixou de valer com a trava de ciclo de vida")
        self.assertTrue(any("trava de ciclo de vida" in item and item.startswith("ponytail:")
                            for item in interface["limitations"]))

    def test_approve_operation_exposes_the_v2_contract_without_the_preview(self) -> None:
        """A11 e A10 (phase 7): `operations.approve` descreve o registro v2 lido das constantes de `integrity/approval.py`."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        approve = data["operations"]["approve"]

        self.assertEqual(approve["status"], data["operations"]["plan_validate"]["status"])
        self.assertEqual(approve["schema_version"], approval_module.APPROVAL_SCHEMA_VERSION)
        self.assertEqual(approve["obsolete_versions"], [1])
        self.assertEqual(approve["record_fields"], sorted(approval_module.APPROVAL_FIELDS))
        self.assertEqual(approve["source_fields"], sorted(approval_module.SOURCE_APPROVAL_FIELDS))
        self.assertEqual(approve["max_record_bytes"], approval_module.MAX_APPROVAL_BYTES)
        # Sem preview: nem exigida, nem vinculada, nem no registro, nem no que a full verifica.
        self.assertIs(approve["requires_preview"], False)
        self.assertEqual(approve["preview_sha256"], "removed")
        self.assertNotIn("preview_sha256", approve["record_fields"])
        self.assertEqual(approve["binds"], ["plan_sha256", "sources"])
        self.assertEqual(approve["release_gate"]["verifies"], ["plan_sha256", "sources"])
        self.assertIn("preview.mp4", approve["release_gate"]["ignores"])
        self.assertEqual(approve["channels"], ["cli", "ui"])
        self.assertEqual(approve["ui"]["binds_loaded_version"], ["plan_sha256", "sources_fingerprint"])
        self.assertIs(approve["ui"]["writes_on_refusal"], False)
        self.assertNotIn("preview", " ".join(approve["envelope_fields"]))
        # Valores do contrato escritos à parte.
        self.assertEqual(approve["schema_version"], 2)
        self.assertEqual(approve["record_fields"], ["approved_at", "plan_sha256", "schema_version", "sources"])
        self.assertEqual(approve["source_fields"], ["sha256", "source_id"])
        # Registro v3 da phase 21 (texto, LUT, look ou faixa cheia), escrito à parte.
        self.assertEqual(
            approve["binding"],
            {
                "schema_version": 3,
                "record_fields": ["approved_at", "fonts", "luts", "plan_sha256", "schema_version", "sources"],
                "font_fields": ["name", "sha256"],
                "lut_fields": ["path", "sha256"],
                "envelope_fields": ["approved_at", "artifact_path", "fonts", "luts", "plan_sha256", "relative_artifact_path", "sources"],
                "binds": ["fonts", "luts"],
                "applies_when": ["text_layer", "captions", "input_lut", "look", "full_range_source"],
            },
        )
        # A preview é só exportação opcional, sem efeito na aprovação, e a full lê só plano e fontes.
        preview = data["operations"]["render_preview"]
        self.assertIs(preview["optional"], True)
        self.assertIs(preview["affects_approval"], False)
        self.assertIn("sem olhar a preview", data["operations"]["render_full"]["reason"])

    def test_a14_source_id_publishes_the_pattern_and_the_reserved_names(self) -> None:
        """A14: `source_id` lê o padrão e a lista de nomes reservados das mesmas constantes de `workdir.py`."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        source_id = data["source_id"]

        self.assertEqual(source_id["pattern"], workdir_module.SOURCE_ID_PATTERN.pattern)
        self.assertEqual(source_id["reserved_names"], sorted(workdir_module.RESERVED_WINDOWS_NAMES))
        self.assertEqual(source_id["reserved_names"], data["plan_selection"]["reserved_names"])
        self.assertEqual(source_id["errors"], ["ARGUMENT_INVALID", "PLAN_INVALID"])
        # Os códigos publicados são os que as duas bordas lançam de verdade: a CLI recusa o nome reservado
        # com o erro de `validate_source_id`, e o plano com o erro único de `plan_error`.
        with self.assertRaises(CliError) as cli_refusal:
            workdir_module.validate_source_id("con")
        plan_refusal = plan_schema.plan_error("source_id reservado")
        self.assertEqual(source_id["errors"], sorted({cli_refusal.exception.code, plan_refusal.code}))

    def test_plan_selection_exposes_the_plan_flag_from_the_workdir_constants(self) -> None:
        """`--plan` (phase 11): comandos, nome, teto, reservados e erros saem das constantes de `workdir.py` e existem no código."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        selection = data["plan_selection"]
        sources = "\n".join(
            module.read_text(encoding="utf-8") for module in sorted(SOURCE_ROOT.rglob("*.py"))
        )

        self.assertEqual(selection["flag"], "--plan")
        self.assertEqual(
            selection["commands"],
            ["plan validate", "approve", "render preview", "render full", "render captions", "proxy build"],
        )
        self.assertEqual(selection["optional"], ["workdir", "plan"])
        self.assertEqual(selection["default"], "plan.json")
        self.assertEqual(selection["location"], "plans/<name>/plan.json")
        self.assertEqual(selection["name_pattern"], workdir_module.SOURCE_ID_PATTERN.pattern)
        self.assertEqual(selection["reserved_names"], sorted(workdir_module.RESERVED_WINDOWS_NAMES))
        self.assertEqual(selection["max_plans"], workdir_module.MAX_PLANS)
        self.assertEqual(selection["max_plans"], 100)
        self.assertEqual(selection["per_plan_artifacts"], ["approval.json", "preview.mp4", "full.mp4"])
        self.assertEqual(selection["shared_with_root"], [".tmp", "analysis", "frames", "proxy"])
        self.assertEqual(
            selection["shared_with_root"],
            sorted({*(p for p in workdir_module.INIT_DIRECTORY_PATHS if "/" not in p), workdir_module.PROXY_DIRECTORY}),
        )
        self.assertEqual(
            selection["errors"], ["PLAN_NAME_INVALID", "PLAN_NOT_FOUND", "WORKDIR_INVALID", "SOURCE_ID_CONFLICT"]
        )
        self.assertEqual(selection["envelope_fields_when_present"], ["unreadable_plans"])
        self.assertIn('"unreadable_plans"', sources)
        for code in selection["errors"]:
            self.assertIn(f'"{code}"', sources, code)

    def test_the_interface_declares_the_per_page_plan_selection_from_the_server_tables(self) -> None:
        """A16 (phase 12): `operations.ui.plan_selection` lê as rotas, os códigos e o status do servidor; a aprovação é por plano."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        interface = data["operations"]["ui"]
        selection = interface["plan_selection"]
        self.assertEqual((selection["scope"], selection["in_url"], selection["default"], selection["param"]),
                         ("per_page", False, "plan.json", "plan"))
        self.assertEqual(selection["query_routes"], sorted(
            route.path for route in ui_server.ROUTES if "plan" in route.query_optional))
        # 2.19.0 e 2.20.0: a lista de pedidos e a edição da legenda também levam o plano da página no corpo.
        self.assertEqual(selection["body_routes"], ["/api/approve", "/api/captions/text", "/api/requests/text", "/api/review/open"])
        # 2.21.0 (P2): a tira e os picos da fonte inteira também levam o plano da página na query.
        self.assertEqual(selection["query_routes"], ["/api/frame", "/api/selection", "/api/source/frame",
                         "/api/source/peaks", "/api/source/selection", "/api/source/stream", "/api/source/strip",
                         "/api/state", "/api/stream"])
        # Nome e teto são os de `--plan`, lidos das constantes de `workdir.py`.
        self.assertEqual(selection["name_pattern"], workdir_module.SOURCE_ID_PATTERN.pattern)
        self.assertEqual(selection["reserved_names"], sorted(workdir_module.RESERVED_WINDOWS_NAMES))
        self.assertEqual(selection["max_plans"], workdir_module.MAX_PLANS)
        self.assertEqual(selection["errors"], ["PLAN_NAME_INVALID", "PLAN_NOT_FOUND"])
        self.assertEqual(selection["http_status"], {"PLAN_NAME_INVALID": 400, "PLAN_NOT_FOUND": 404})
        self.assertEqual(selection["commands_without_plan"], ["ui start", "ui stop", "ui clean"])
        self.assertEqual(selection["state_fields"], ["plan_name", "plans", "plans_error"])
        for code in selection["errors"]:
            self.assertIn(code, interface["security"]["errors"])
        # `ui start`, `ui stop` e `ui clean` não ganharam opção de plano (A15).
        for name in ("start", "stop", "clean"):
            self.assertNotIn("plan", interface["commands"][name]["optional"], name)
        # A aprovação pelo botão é por plano, com a recusa antes de gravar, e a CLI segue declarando `--plan`.
        approve = data["operations"]["approve"]
        self.assertIs(approve["ui"]["per_plan"], True)
        self.assertEqual(approve["ui"]["refuses_before_write"], ["SOURCE_ID_CONFLICT", "WORKDIR_INVALID"])
        self.assertIs(interface["approval"]["per_plan"], True)
        # 2.20.0 (P7): a interface grava a aprovação e, só no texto de uma legenda, o `plan.json` do plano da página.
        self.assertEqual(interface["writes"], ["approval.json", "plan.json"])
        self.assertNotIn("ui", data["plan_selection"]["commands"])

    def test_ui_states_and_public_codes_exist_in_the_code(self) -> None:
        """Os estados e os códigos de erro que o inventário cita são textos reais do código (nada inventado à mão)."""

        with workspace_tempdir() as root:
            data = collect_capabilities(root)
        interface = data["operations"]["ui"]
        approve = data["operations"]["approve"]
        sources = "\n".join(
            module.read_text(encoding="utf-8") for module in sorted(SOURCE_ROOT.rglob("*.py"))
        )
        instance = (SOURCE_ROOT / "ui" / "instance.py").read_text(encoding="utf-8")

        for command in interface["commands"].values():
            for state in command["states"]:
                self.assertIn(f'"{state}"', instance, state)
            for code in command["errors"]:
                self.assertIn(f'"{code}"', sources, code)
        for code in (
            *interface["security"]["errors"],
            approve["release_gate"]["stale"],
            approve["release_gate"]["required"],
            approve["ui"]["changed"],
        ):
            self.assertIn(f'"{code}"', sources, code)

    def test_documentation_covers_the_review_interface_and_the_v2_approval(self) -> None:
        """A11 e C4 (phase 7): a documentação descreve `ui`, a aprovação v2 e a quebra da 2.0.0, sem o contrato anterior."""

        contents = {path: " ".join(path.read_text(encoding="utf-8").split()) for path in DOCUMENTATION_PATHS}
        combined = "\n".join(contents.values())
        agents = "\n".join(contents[path] for path in PROJECT_DOC_PATHS)
        skill = contents[DOCUMENTATION_PATHS[0]]

        for marker in (
            "Interface de revisão, Phase 7",
            "ui start",
            "ui stop",
            "operations.ui",
            "operations.approve",
            "tests/test_ui_server.py",
            "tests/test_live_stream.py",
            "tests/e2e/test_phase_7_flow.py",
            "render/live.py",
            "Quebra de contrato (2.0.0, major)",
            "`schema_version` 2",
            "`preview_sha256`",
            "`APPROVAL_STALE`",
            "`APPROVAL_PLAN_CHANGED`",
            "Aprovar esta versão",
            "exportação opcional",
        ):
            self.assertIn(marker, agents, marker)
        # Resoluções, tetos e inatividade citados na documentação do projeto saem das mesmas constantes do servidor.
        for resolution in live.RESOLUTIONS:
            self.assertIn(f"`{resolution}`", agents)
        self.assertIn(f"{ui_limits.SESSION_LIMIT} sessões", agents)
        self.assertIn(f"{ui_limits.MAX_PROCESSES_PER_SESSION} FFmpeg por sessão", agents)
        self.assertIn(f"{ui_limits.IDLE_TIMEOUT_S // 3600} h sem pedidos", agents)
        self.assertIn(f"{int(ui_limits.SESSION_ACTIVE_S)} s", agents)
        self.assertIn(ui_limits.CONTENT_SECURITY_POLICY, agents)
        for marker in ("ui start", "ui stop", "Aprovar esta versão", "`APPROVAL_STALE`", "`approve` não exige `preview.mp4`"):
            self.assertIn(marker, skill, marker)
        # Todo módulo e todo estático da interface aparecem no mapa de estrutura.
        for module in sorted((SOURCE_ROOT / "ui").glob("*.py")):
            if module.name != "__init__.py":
                self.assertIn(f"`{module.name}`", agents, module.name)
        for asset in sorted((SOURCE_ROOT / "ui" / "static").iterdir()):
            self.assertIn(f"`{asset.name}`", agents, asset.name)
        # Afirmações anteriores à phase 7 que o contrato 2.0.0 tornou falsas.
        for stale in (
            "aprovação explícita do plano e da preview vigente",
            "exige `preview.mp4` regular já publicada",
            "hash da preview e lista ordenada de hashes das fontes",
            "exige `plan.json`, `preview.mp4`, `approval.json`",
            "o plano, a preview e as fontes coincidirem por SHA-256",
            "A aprovação continua vinculando plano canônico, preview e originais",
            "Versão 1.3.0",
        ):
            self.assertNotIn(stale, combined)

    def test_root_json_flag_is_preserved_before_subcommand(self) -> None:
        """Confirma as duas posições aceitas para `--json` sem alterar o envelope."""

        result = run_module("--json", "capabilities")
        payload = json.loads(result.stdout)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(payload["command"], "capabilities")

    def test_recommendation_prefers_cuda_small_then_cpu_base_then_tiny(self) -> None:
        """Confirma a ordem explícita de recomendação sem inventar modelo remoto."""

        self.assertEqual(
            choose_recommendation({"available": ["base", "small"]}, "available")["model"],
            "small",
        )
        self.assertEqual(
            choose_recommendation({"available": ["base"]}, "missing")["device"],
            "cpu",
        )
        self.assertEqual(
            choose_recommendation({"available": ["tiny"]}, "missing")["model"],
            "tiny",
        )
        self.assertEqual(
            choose_recommendation({"available": []}, "missing")["status"],
            "missing",
        )

    def test_model_inventory_uses_installer_contract(self) -> None:
        """Confirma que modelo completo é disponível e modelo sem vocabulário é rejeitado."""

        with workspace_tempdir() as root:
            base = root / "base"
            base.mkdir()
            for filename in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
                (base / filename).write_bytes(b"fixture")

            tiny = root / "tiny"
            tiny.mkdir()
            for filename in ("config.json", "model.bin", "tokenizer.json"):
                (tiny / filename).write_bytes(b"fixture")

            data = collect_capabilities(root)
            models = {item["name"]: item for item in data["models"]["models"]}

            self.assertEqual(models["base"]["status"], "available")
            self.assertEqual(models["tiny"]["status"], "unsupported")
            self.assertEqual(data["recommendation"]["model"], "base")

    def test_render_capabilities_require_the_declared_encoders(self) -> None:
        """Confirma que render indisponível aparece antes da execução sem libx264."""

        ffmpeg = {
            "status": "available",
            "version": "fixture",
            "tools": {
                "ffmpeg": {"status": "available", "path": "ffmpeg", "version": "fixture"},
                "ffprobe": {"status": "available", "path": "ffprobe", "version": "fixture"},
            },
            "encoders": {
                "status": "unsupported",
                "available": ["aac"],
                "missing": ["libx264"],
                "reason": "libx264 ausente",
            },
            "filters": {
                "status": "available",
                "available": ["drawtext", "zscale"],
                "missing": [],
                "reason": "fixture",
            },
        }
        with workspace_tempdir() as root:
            with patch(
                "editor.capabilities.dependencies.detect_ffmpeg",
                return_value=ffmpeg,
            ):
                data = collect_capabilities(root)

        self.assertEqual(data["operations"]["render_preview"]["status"], "unsupported")
        self.assertEqual(data["operations"]["render_full"]["status"], "unsupported")
        self.assertEqual(data["operations"]["proxy_build"]["status"], "unsupported")
        self.assertEqual(data["render"]["proxy"]["status"], "unsupported")

    def test_render_capabilities_require_the_external_filters(self) -> None:
        """Build sem drawtext e zscale (como o `ffmpeg` do Homebrew) marca o render como não suportado."""

        ffmpeg = {
            "status": "available",
            "version": "fixture",
            "tools": {
                "ffmpeg": {"status": "available", "path": "ffmpeg", "version": "fixture"},
                "ffprobe": {"status": "available", "path": "ffprobe", "version": "fixture"},
            },
            "encoders": {"status": "available", "available": ["libx264", "aac"], "missing": [], "reason": "fixture"},
            "filters": {"status": "unsupported", "available": [], "missing": ["drawtext", "zscale"], "reason": "fixture"},
        }
        with workspace_tempdir() as root:
            with patch("editor.capabilities.dependencies.detect_ffmpeg", return_value=ffmpeg):
                data = collect_capabilities(root)

        self.assertEqual(data["operations"]["render_preview"]["status"], "unsupported")
        self.assertEqual(data["operations"]["render_full"]["status"], "unsupported")
        self.assertIn("drawtext", data["operations"]["render_full"]["requires"])
        self.assertEqual(data["operations"]["proxy_build"]["status"], "available")

    def test_filter_probe_parses_ffmpeg_filter_listing(self) -> None:
        """A sondagem lê o nome na segunda coluna de `ffmpeg -filters` e lista o que falta."""

        listing = " T.. = Timeline support\n ------\n T. drawtext          V->V       Draw text.\n .S lut3d             V->V       LUT.\n"
        with patch("editor.dependencies.run_local_probe", return_value={"returncode": 0, "output": listing}):
            result = editor_dependencies.probe_ffmpeg_filters(Path("ffmpeg"))
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result["available"], ["drawtext"])
        self.assertEqual(result["missing"], ["zscale"])

    def test_proxy_build_requires_only_the_video_encoder(self) -> None:
        """Confirma que `proxy build` segue disponível sem AAC, pois copia o áudio da fonte."""

        ffmpeg = {
            "status": "available",
            "version": "fixture",
            "tools": {
                "ffmpeg": {"status": "available", "path": "ffmpeg", "version": "fixture"},
                "ffprobe": {"status": "available", "path": "ffprobe", "version": "fixture"},
            },
            "encoders": {
                "status": "unsupported",
                "available": ["libx264"],
                "missing": ["aac"],
                "reason": "aac ausente",
            },
            "filters": {
                "status": "available",
                "available": ["drawtext", "zscale"],
                "missing": [],
                "reason": "fixture",
            },
        }
        with workspace_tempdir() as root:
            with patch(
                "editor.capabilities.dependencies.detect_ffmpeg",
                return_value=ffmpeg,
            ):
                data = collect_capabilities(root)

        self.assertEqual(data["operations"]["render_preview"]["status"], "unsupported")
        self.assertEqual(data["operations"]["proxy_build"]["status"], "available")

    def test_cuda_capability_requires_a_working_ctranslate_runtime(self) -> None:
        """Confirma que driver e backend presentes não bastam para recomendar CUDA."""

        gpu = {
            "status": "available",
            "path": "nvidia-smi",
            "devices": [{"status": "available", "name": "fixture", "memory_bytes": 1}],
        }
        whisper = {"status": "available", "packages": {}}
        runtime = {
            "status": "unsupported",
            "device_count": 0,
            "reason": "runtime ausente",
        }
        models = {
            "status": "available",
            "root": "models",
            "available": ["base", "small"],
            "models": [],
        }
        with (
            patch("editor.capabilities.dependencies.detect_gpu", return_value=gpu),
            patch("editor.capabilities.dependencies.detect_whisper_backend", return_value=whisper),
            patch("editor.capabilities.dependencies.detect_cuda_runtime", return_value=runtime),
            patch("editor.capabilities.dependencies.discover_models", return_value=models),
        ):
            data = collect_capabilities(Path("models"))

        self.assertEqual(data["dependencies"]["cuda"]["status"], "unsupported")
        self.assertEqual(data["devices"]["cuda"]["status"], "unsupported")
        self.assertEqual(data["recommendation"]["device"], "cpu")
        self.assertEqual(data["devices"]["auto"]["resolves_to"], "cpu")

    @contextmanager
    def _gpu_with_cublas(self, cublas_loads: bool) -> Iterator[None]:
        """Simula só a fronteira externa: GPU, modelos, contagem do CTranslate2 e a carga do cuBLAS.

        `detect_cuda_runtime` roda real; o padrão de substituir a própria sonda não falharia
        antes da correção (A16/A18).
        """

        gpu = {
            "status": "available",
            "path": "nvidia-smi",
            "devices": [{"status": "available", "name": "fixture", "memory_bytes": 1}],
        }
        models = {"status": "available", "root": "models", "available": ["base", "small"], "models": []}
        fake_ctranslate2 = SimpleNamespace(get_cuda_device_count=lambda: 1)
        if cublas_loads:
            loader = patch("editor.dependencies.ctypes.CDLL")
        else:
            loader = patch(
                "editor.dependencies.ctypes.CDLL",
                side_effect=OSError("C:/segredo/cublas64_12.dll nao encontrada"),
            )
        with (
            patch.dict(sys.modules, {"ctranslate2": fake_ctranslate2}),
            loader,
            patch("editor.capabilities.dependencies.detect_gpu", return_value=gpu),
            patch(
                "editor.capabilities.dependencies.detect_whisper_backend",
                return_value={"status": "available", "packages": {}},
            ),
            patch("editor.capabilities.dependencies.discover_models", return_value=models),
        ):
            yield

    def test_a16_cuda_is_missing_when_cublas_cannot_load(self) -> None:
        """A16: GPU enumerada sem cuBLAS carregável vira `missing` sem caminho e `auto` resolve para cpu."""

        with self._gpu_with_cublas(cublas_loads=False):
            data = collect_capabilities(Path("models"))

        self.assertEqual(data["dependencies"]["cuda"]["status"], "missing")
        self.assertEqual(data["devices"]["cuda"]["status"], "missing")
        self.assertEqual(data["devices"]["auto"]["resolves_to"], "cpu")
        self.assertEqual(data["recommendation"]["device"], "cpu")
        reason = data["dependencies"]["cuda"]["runtime"]["reason"]
        self.assertIn(editor_dependencies.CUDA_BLAS_LIBRARY, reason)
        self.assertNotIn("segredo", reason)
        self.assertNotIn("/", reason)

    def test_a18_cuda_stays_available_when_cublas_loads(self) -> None:
        """A18: GPU enumerada com cuBLAS carregável segue `available` e `auto` resolve para cuda."""

        with self._gpu_with_cublas(cublas_loads=True):
            data = collect_capabilities(Path("models"))

        self.assertEqual(data["dependencies"]["cuda"]["status"], "available")
        self.assertEqual(data["devices"]["auto"]["resolves_to"], "cuda")

    def test_metal_probe_never_fails_and_reports_without_error(self) -> None:
        """Confirma que a sonda Metal best effort nunca levanta e informa status sem erro."""

        probe = editor_dependencies.detect_metal()

        self.assertIn(probe["status"], {"available", "missing"})
        self.assertTrue(probe["reason"])

    def test_metal_missing_keeps_cpu_recommendation(self) -> None:
        """Confirma que Metal ausente mantém CPU como recomendação sem falhar capabilities."""

        models = {
            "status": "available",
            "root": "models",
            "available": ["base"],
            "models": [],
        }
        with (
            patch(
                "editor.capabilities.dependencies.detect_metal",
                return_value={"status": "missing", "reason": "fixture sem Metal"},
            ),
            patch(
                "editor.capabilities.dependencies.discover_models",
                return_value=models,
            ),
        ):
            with workspace_tempdir() as root:
                data = collect_capabilities(root)

        self.assertEqual(data["devices"]["metal"]["status"], "missing")
        self.assertFalse(data["devices"]["metal"]["recommended"])
        self.assertEqual(data["recommendation"]["device"], "cpu")
        self.assertEqual(data["devices"]["auto"]["resolves_to"], "cpu")

    def test_metal_available_does_not_change_cpu_baseline(self) -> None:
        """Confirma que Metal disponível é só reporte e o baseline continua CPU nesta fatia."""

        models = {
            "status": "available",
            "root": "models",
            "available": ["base"],
            "models": [],
        }
        with (
            patch(
                "editor.capabilities.dependencies.detect_metal",
                return_value={"status": "available", "reason": "fixture com Metal"},
            ),
            patch(
                "editor.capabilities.dependencies.discover_models",
                return_value=models,
            ),
        ):
            with workspace_tempdir() as root:
                data = collect_capabilities(root)

        self.assertEqual(data["devices"]["metal"]["status"], "available")
        self.assertFalse(data["devices"]["metal"]["recommended"])
        self.assertEqual(data["recommendation"]["device"], "cpu")

    def test_auto_resolves_cpu_int8_when_metal_missing(self) -> None:
        """Confirma que auto resolve CPU int8 com modelo base mesmo sem Metal."""

        with workspace_tempdir() as workdir:
            model_root = workdir / "models"
            model_root.mkdir()
            base = model_root / "base"
            base.mkdir()
            for filename in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
                (base / filename).write_bytes(b"fixture")
            models = {
                "status": "available",
                "root": str(model_root),
                "available": ["base"],
                "models": [
                    {"name": "base", "status": "available", "path": str(base)},
                ],
            }
            with (
                patch("editor.whisper_backend.default_model_root", return_value=model_root),
                patch(
                    "editor.whisper_backend.dependencies.discover_models",
                    return_value=models,
                ),
                patch(
                    "editor.whisper_backend.dependencies.detect_gpu",
                    return_value={"status": "missing"},
                ),
                patch(
                    "editor.whisper_backend.dependencies.detect_whisper_backend",
                    return_value={"status": "available"},
                ),
                patch(
                    "editor.whisper_backend.dependencies.detect_metal",
                    return_value={"status": "missing", "reason": "fixture sem Metal"},
                ),
            ):
                config = resolve_config(None, "auto")

        self.assertEqual(config.device, "cpu")
        self.assertEqual(config.compute_type, "int8")
        self.assertEqual(config.model_name, "base")


    def test_filter_flag_and_ceiling_follow_host(self) -> None:
        """Confirma -/filter_complex em todo sistema, com teto 32767 no Windows e o limite do sistema nos demais."""

        with patch("editor.dependencies.is_windows", return_value=True):
            self.assertEqual(editor_dependencies.ffmpeg_filter_option(), "-/filter_complex")
            self.assertEqual(editor_dependencies.max_command_characters(), 32_767)
            with workspace_tempdir() as root:
                data = collect_capabilities(root)
            self.assertEqual(data["render"]["filter_transport"], "file")
            self.assertEqual(data["render"]["filter_option"], "-/filter_complex")
            self.assertEqual(data["render"]["max_command_characters"], 32_767)
            self.assertEqual(data["limits"]["max_command_characters"], 32_767)

        with (
            patch("editor.dependencies.is_windows", return_value=False),
            patch("editor.dependencies.os.sysconf", return_value=262_144, create=True),
        ):
            self.assertEqual(editor_dependencies.ffmpeg_filter_option(), "-/filter_complex")
            self.assertEqual(editor_dependencies.max_command_characters(), 262_144)
            with workspace_tempdir() as root:
                data = collect_capabilities(root)
            self.assertEqual(data["render"]["filter_option"], "-/filter_complex")
            self.assertEqual(data["render"]["max_command_characters"], 262_144)
            self.assertEqual(data["limits"]["max_command_characters"], 262_144)

    def test_filter_ceiling_falls_back_without_sysconf(self) -> None:
        """Confirma que sem SC_ARG_MAX a capabilities informa o fallback POSIX sem falhar."""

        with (
            patch("editor.dependencies.is_windows", return_value=False),
            patch("editor.dependencies.os.sysconf", side_effect=OSError("sem limite"), create=True),
        ):
            self.assertEqual(
                editor_dependencies.max_command_characters(),
                editor_dependencies.FALLBACK_POSIX_MAX_COMMAND_CHARACTERS,
            )

    def test_font_origin_follows_host_without_silent_fallback(self) -> None:
        """Confirma que Windows informa registry HKCU/HKLM e demais informam fc-match com fallback rejeitado."""

        with patch("editor.dependencies.is_windows", return_value=True):
            self.assertEqual(editor_dependencies.font_lookup_source(), "registry")
            self.assertEqual(editor_dependencies.font_registry_hives(), ["HKCU", "HKLM"])
            with workspace_tempdir() as root:
                data = collect_capabilities(root)
            self.assertEqual(data["fonts"]["renderer"], "fontfile")
            self.assertEqual(data["fonts"]["source"], "registry")
            self.assertEqual(data["fonts"]["registry"], ["HKCU", "HKLM"])
            self.assertEqual(data["fonts"]["fallback"], "reject")

        with patch("editor.dependencies.is_windows", return_value=False):
            self.assertEqual(editor_dependencies.font_lookup_source(), "fc-match")
            self.assertEqual(editor_dependencies.font_registry_hives(), [])
            with workspace_tempdir() as root:
                data = collect_capabilities(root)
            self.assertEqual(data["fonts"]["renderer"], "fontfile")
            self.assertEqual(data["fonts"]["source"], "fc-match")
            self.assertEqual(data["fonts"]["registry"], [])
            self.assertEqual(data["fonts"]["fallback"], "reject")

    def test_resolve_without_exe_prioritizes_tools_bundle(self) -> None:
        """Confirma que fora do Windows a resolução prioriza .tools/ffmpeg sem sufixo .exe."""

        with workspace_tempdir() as root:
            bundle = root / ".tools" / "ffmpeg"
            bundle.mkdir(parents=True)
            candidate = bundle / "ffmpeg"
            candidate.write_bytes(b"fixture")
            with (
                patch("editor.dependencies.is_windows", return_value=False),
                patch("editor.dependencies._package_root", return_value=root),
                patch("editor.dependencies.Path.cwd", return_value=root),
                patch("editor.dependencies.shutil.which", return_value=None),
            ):
                resolved = editor_dependencies.resolve_executable("ffmpeg")
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved.name, "ffmpeg")
            self.assertNotEqual(resolved.suffix, ".exe")

    @unittest.skipIf(os.name == "nt", "link simbólico sem privilégio exige POSIX")
    def test_path_symlink_resolves_to_regular_target_but_bundle_link_is_rejected(self) -> None:
        """O PATH aceita link (padrão do Homebrew) e devolve o destino; o bundle `.tools` continua sem link."""

        with workspace_tempdir() as root:
            real = root / "cellar" / "ffmpeg"
            real.parent.mkdir()
            real.write_bytes(b"fixture")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "ffmpeg").symlink_to(real)
            (bin_dir / "broken").symlink_to(root / "missing")
            (bin_dir / "folder").symlink_to(root / "cellar")
            bundle = root / ".tools" / "ffmpeg"
            bundle.mkdir(parents=True)
            (bundle / "ffmpeg").symlink_to(real)
            with (
                patch("editor.dependencies.is_windows", return_value=False),
                patch("editor.dependencies._package_root", return_value=root),
                patch("editor.dependencies.Path.cwd", return_value=root),
                patch("editor.dependencies.shutil.which", side_effect=lambda name: str(bin_dir / name)),
            ):
                self.assertEqual(editor_dependencies.resolve_executable("ffmpeg"), real.resolve())
                self.assertIsNone(editor_dependencies.resolve_executable("broken"))
                self.assertIsNone(editor_dependencies.resolve_executable("folder"))
            with (
                patch("editor.dependencies.is_windows", return_value=False),
                patch("editor.dependencies._package_root", return_value=root),
                patch("editor.dependencies.Path.cwd", return_value=root),
                patch("editor.dependencies.shutil.which", return_value=None),
            ):
                self.assertIsNone(editor_dependencies.resolve_executable("ffmpeg"))


if __name__ == "__main__":
    unittest.main()
