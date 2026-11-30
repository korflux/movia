"""Allowlist estrutural do schema v2 do plano linear."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
from typing import Any

from ..contracts import CliError, EXIT_CODES


ROOT_FIELDS = frozenset(
    {
        "schema_version",
        "profile",
        "sources",
        "segments",
        "cuts",
        "layers",
        "audio_processing",
        "captions",
        "audio_tracks",
    }
)
PLAN_SCHEMA_VERSION = 2
# `filter` em `profile`, `segments[].video`, `segments[].audio` e `audio_processing` é o filtro FFmpeg livre (PLAN-03),
# validado por `plan/filters.py`.
PROFILE_FIELDS = frozenset(
    {"aspect_ratio", "max_full_width", "letterbox", "grain", "vignette", "filter", "hdr_tonemap"}
)
HDR_TONEMAP_DEFAULT = True
"""`profile.hdr_tonemap` (2.17.0, decisão 1 do plano aprovado em 2026-11-29): fonte HDR usada sem `input_lut` passa por
tone mapping para SDR BT.709; `false` mantém a conversão direta da 2.16 (imagem lavada e aviso `HDR_NOT_TONEMAPPED`)."""
HDR_TONEMAP_OPERATOR = "hable"
"""Curva do `tonemap` do FFmpeg: `hable` comprime os realces sem estourá-los e mantém o meio-tom natural."""
HDR_TONEMAP_REFERENCE_NITS = 100
"""Luminância de referência (`npl` do `zscale`) com que o PQ e o HLG viram luz linear antes do tone mapping."""
DEFAULT_MAX_FULL_WIDTH = 1_920
MIN_MAX_FULL_WIDTH = 32
MAX_MAX_FULL_WIDTH = 3_840
MAX_FULL_WIDTH_STEP = 32

# --- Perfil de saída: proporções e canvas (fonte única de validação, render e capabilities) ---
LANDSCAPE_ASPECT_RATIO = "16:9"
"""Única proporção cujo canvas é derivado da largura da fonte e limitado por `max_full_width`."""

ASPECT_RATIOS = ("16:9", "9:16", "1:1", "4:5")
"""Allowlist de `profile.aspect_ratio`; a ordem é a de exibição em mensagens e em `capabilities`."""

ASPECT_RATIO_TERMS = {"16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1), "4:5": (4, 5)}
"""Largura e altura relativas de cada proporção, usadas para comparar a proporção de uma fonte."""

FIXED_CANVAS_DIMENSIONS = {
    "9:16": {"full": (1_080, 1_920), "preview": (404, 720)},
    "1:1": {"full": (1_080, 1_080), "preview": (720, 720)},
    "4:5": {"full": (1_080, 1_350), "preview": (576, 720)},
}
"""Tamanho de plataforma das proporções não 16:9, independente da resolução das fontes.

Todas as dimensões são pares (exigência de `yuv420p`) e o lado maior da preview é 720.
"""

FULL_WIDTH_ALIGNMENT = 16
"""Alinhamento legado da largura da full 16:9, preservado para a full continuar inalterada (decisão 14).

A full 16:9 usa este alinhamento sempre que o canvas legado (largura alinhada a 16 e altura
`largura * 9 // 16` reduzida a par) é aceito pela checagem do MP4 (`LANDSCAPE_RATIO_TOLERANCE`);
só quando ele seria recusado entra `FULL_FALLBACK_WIDTH_ALIGNMENT`. Ver `canvas_dimensions`.
"""

FULL_FALLBACK_WIDTH_ALIGNMENT = 32
"""Alinhamento da full 16:9 onde o canvas legado seria recusado, o mesmo da preview.

Com altura exata `largura * 9 / 16`, largura e altura só são ambas pares (exigência de
`yuv420p`) quando a largura é múltipla de 32. Nas larguras múltiplas ímpares de 16 (1200, 1360,
1680...) o canvas legado tem altura ímpar reduzida a par e razão fora da tolerância, e a checagem
do MP4 recusava a full recém-renderizada (RENDER_FAILED); com 32 a fonte de 1200x674 sai em
1184x666, com razão 16:9 exata.
"""

LANDSCAPE_RATIO_TOLERANCE = 0.001
"""Desvio máximo aceito entre largura/altura de um MP4 16:9 renderizado e 16/9.

Fonte única da tolerância: `canvas_dimensions` a usa para saber se o canvas legado da full seria
aceito e `render/preview.py` (`_validate_rendered_preview`) a usa para recusar o MP4 renderizado.
"""

PREVIEW_WIDTH_ALIGNMENT = 32
"""Alinhamento da largura da preview 16:9, que mantém ambas as dimensões pares em `yuv420p`."""

# --- Acabamento global: letterbox, grão e vinheta (`profile.letterbox`, `profile.grain`, `profile.vignette`, phase 13) ---
# Fonte única das opções, das faixas e do mapeamento para os filtros, lida pela validação, pelo grafo
# (`render/ffmpeg_graph.py`) e por `capabilities`. Os três são opcionais e, ausentes, o grafo e a
# saída são os da 2.4.0. Entram no grafo global, depois da montagem e antes das camadas e legendas.
LETTERBOX_ASPECT_RATIO = "2.39:1"
"""Único valor aceito em `profile.letterbox`; só vale com `aspect_ratio` 16:9."""

LETTERBOX_RATIO_TERMS = (239, 100)
"""Largura e altura relativas de `LETTERBOX_ASPECT_RATIO`, em inteiros para o grafo montar a máscara sem decimal."""

LETTERBOX_BAND_FRACTION = (1 - (16 / 9) / (LETTERBOX_RATIO_TERMS[0] / LETTERBOX_RATIO_TERMS[1])) / 2
"""Fração da altura do canvas 16:9 coberta por cada faixa preta (cerca de 0,1281, ou 138 px em 1080).

A área visível é o retângulo 2.39:1 centrado; a faixa de cima e a de baixo dividem o resto. O grafo
calcula a mesma faixa por `ih` e `iw` (sem número fixo por canvas) e a arredonda a um par de pixels;
esta fração serve à validação (caixas padrão e aviso de caixa sobre a borda).
"""

GRAIN_MIN = 1
GRAIN_MAX = 20
"""Faixa inteira de `profile.grain`, aplicada direto como `alls` do filtro `noise` (amplitude em níveis de 0 a 255).

20 já é um grão marcado; acima disso o ruído passa a esconder o detalhe do quadro.
"""
# ponytail: grão em níveis absolutos e pixel de 1 px, sem escala da full para a preview e as frações (ao contrário do RENDER-04), então a aparência relativa difere e não foi verificada; escalar pela razão das larguras se a revisão em 720 px enganar o julgamento do grão

GRAIN_SEED = 1
"""Semente fixa do `noise` (`all_seed`): com `allf=u` (sem `t`) o padrão é o mesmo em todos os quadros e em toda execução."""

VIGNETTE_MIN = 0.0
VIGNETTE_MAX = 1.0
"""Faixa de `profile.vignette`; 0 não escurece nada (o grafo não acrescenta o filtro) e 1 é o mais forte."""

VIGNETTE_MAX_ANGLE_RAD = math.pi / 4
"""Ângulo do filtro `vignette` quando `profile.vignette` é 1, e teto da escala.

No `vignette` do FFmpeg quanto MAIOR o ângulo, mais escuro o canto (medido num quadro cinza 128 de 640x360 com
`dither=0`: 0,01 rad deixa o canto em 127; π/5, o padrão do filtro, em 43; π/4 em 17; π/2 em 0 e já escurece a
borda inteira). O teto π/4 deixa o canto quase preto e o centro intacto (128), sem apagar o quadro; a intensidade
declarada multiplica esse ângulo, então 0 é sem efeito e a escala cresce de forma contínua até o teto.
"""


def vignette_angle_rad(intensity: float) -> float:
    """Ângulo do filtro `vignette` para a intensidade declarada (proporcional, de 0 a `VIGNETTE_MAX_ANGLE_RAD`)."""

    return intensity * VIGNETTE_MAX_ANGLE_RAD


def letterbox_visible_box(box: Mapping[str, float]) -> dict[str, float]:
    """Reescala uma caixa normalizada do canvas para dentro da área visível do letterbox.

    Mantém `x` e `width` e mapeia `y` e `height` para o retângulo entre as faixas. Serve às caixas
    padrão das legendas quando o letterbox está declarado.
    """

    visible = 1 - 2 * LETTERBOX_BAND_FRACTION
    return {
        "x": box["x"],
        "y": round(LETTERBOX_BAND_FRACTION + box["y"] * visible, 6),
        "width": box["width"],
        "height": round(box["height"] * visible, 6),
    }


SOURCE_FIELDS = frozenset({"id", "kind", "path", "input_lut"})
"""`input_lut` (phase 21) é o caminho de um `.cube`, só em fonte `kind: "video"`: a LUT de conversão (por exemplo, de
log para BT.709) vale em todo uso da fonte, em segmento e em camada `type: "video"`."""

SEGMENT_FIELDS = frozenset({"video", "audio"})
VIDEO_FIELDS = frozenset({"source_id", "in_s", "out_s", "fit", "motion", "reframe", "look", "filter"})

# --- LUT de conversão e look (`sources[].input_lut`, `segments[].video.look`, phase 21) ---
# Fonte única das extensões, dos limites do `.cube` e dos campos do look, lida pela validação (`plan/lut.py`,
# `plan/validation.py`) e, depois, por `capabilities`.
CUBE_EXTENSION = ".cube"
"""Única extensão aceita para `input_lut` e `look.path` (sem diferenciar maiúsculas)."""

CUBE_MAX_BYTES = 16 * 1024**2
"""Teto de tamanho do `.cube`: acima disso o arquivo é recusado antes de qualquer leitura."""

CUBE_SIZE_RANGE = (2, 65)
"""Faixa fechada de `LUT_3D_SIZE` aceita, `(mínimo, máximo)`; o arquivo tem exatamente `N^3` linhas de dados."""

LOOK_FIELDS = frozenset({"path", "intensity"})
LOOK_DEFAULTS = {"intensity": 1.0}
"""Intensidade quando o look não a declara: 1 aplica a LUT inteira."""

LOOK_RANGES = {"intensity": (0.0, 1.0)}
"""Faixa fechada da intensidade, `(mínimo, máximo)`: 0 equivale a não aplicar o look e 1 aplica a LUT inteira."""
MOTION_FIELDS = frozenset({"from", "to"})
MOTION_STATE_FIELDS = frozenset({"x", "y", "zoom"})
MOTION_ZOOM_MIN = 0.5
MOTION_ZOOM_MAX = 4.0

# --- Reenquadramento por keyframes (`segments[].video.reframe`, phase 5) ---
# Fonte única da allowlist e dos limites, lida pela validação, pelo grafo e (T4) por `capabilities`.
REFRAME_FIELDS = frozenset({"keyframes"})
"""Única chave aceita em `reframe`; qualquer outra é campo não permitido."""

KEYFRAME_FIELDS = frozenset({"t_s", "x", "y", "zoom", "interpolation"})
"""Campos de cada keyframe; `zoom` e `interpolation` são opcionais."""

MAX_REFRAME_KEYFRAMES = 32
# ponytail: 32 keyframes por segmento, ampliar quando um acompanhamento real precisar de marcação mais densa
REFRAME_ZOOM_MIN = 1.0
REFRAME_ZOOM_MAX = 4.0
DEFAULT_REFRAME_ZOOM = REFRAME_ZOOM_MIN
"""Zoom 1.0 é o maior recorte da proporção do canvas que cabe na fonte."""

REFRAME_INTERPOLATIONS = ("ease", "linear")
"""Curvas por trecho: `ease` é `3p² - 2p³` e `linear` é velocidade constante."""

DEFAULT_REFRAME_INTERPOLATION = "ease"
MAX_CUT_DURATION_SECONDS = 30.0
AUDIO_FIELDS = frozenset({"mode", "tracks", "filter"})
TRACK_FIELDS = frozenset({"source_id", "in_s", "out_s", "gain_db", "loop"})
CUT_FIELDS = frozenset({"after_segment", "type", "duration_s", "crossfade"})
"""Campos de `cuts[]`. `crossfade` (phase 18) é booleano opcional, padrão `false`: com `true` a sobreposição do corte J ou L
ganha fade equal-power (`afade curve=qsin`) nos dois lados, com a duração de `duration_s`. Ausente, o plano, o hash e o
grafo são os da 2.9.0."""

# --- Trilhas de áudio com posição própria (`audio_tracks[]`, phase 17) ---
# Fonte única da allowlist, dos roles, das faixas e dos tetos, lida pela validação, pelo grafo e por `capabilities`.
# Campo opcional de topo: ausente, o plano, o hash e o grafo são os da 2.8.0. Com a lista vazia o grafo e a validação são
# os de antes, mas o documento cru ganha a chave e `plan_sha256` muda (a 2.8.0 recusava o campo).
AUDIO_TRACK_FIELDS = frozenset(
    {"source_id", "role", "start_s", "end_s", "in_s", "gain_db", "loop", "fade_in_s", "fade_out_s", "gain_points"}
)
"""Campos de cada trilha; `source_id`, `role`, `start_s` e `end_s` são obrigatórios e o resto tem padrão."""

AUDIO_TRACK_ROLES = ("voice", "music", "effect")
"""Allowlist de `role`. É o barramento do ducking (phase 19): `voice` conta como fala e dispara a redução, `music` é a
única reduzida e `effect` não é reduzido nem dispara. Sem `audio_processing.ducking` o `role` só é validado e registrado."""

GAIN_POINT_FIELDS = frozenset({"t_s", "gain_db"})
"""Campos de cada ponto de ganho, com `t_s` contado do início da trilha."""

AUDIO_TRACK_GAIN_MIN_DB = -60.0
AUDIO_TRACK_GAIN_MAX_DB = 12.0
"""Faixa do ganho da trilha, de cada ponto de ganho e da faixa de segmento (mesma regra de `_validate_track`)."""

MAX_AUDIO_TRACKS = 32
# ponytail: 32 trilhas por plano, ampliar quando uma montagem real precisar de mais camadas sonoras simultâneas
MAX_AUDIO_TRACK_GAIN_POINTS = 64
# ponytail: 64 pontos de ganho por trilha, ampliar quando uma automação real precisar de curva mais densa
LAYER_COMMON_FIELDS = frozenset(
    {"type", "start_s", "end_s", "x", "y", "width", "height"}
)
TEXT_LAYER_FIELDS = LAYER_COMMON_FIELDS | frozenset(
    {"text", "font", "size_px", "color", "align", "wrap", "shadow", "outline", "box"}
)
IMAGE_LAYER_FIELDS = LAYER_COMMON_FIELDS | frozenset({"source_id", "fit"})
VIDEO_LAYER_FIELDS = LAYER_COMMON_FIELDS | frozenset(
    {"source_id", "in_s", "out_s", "fit"}
)

# --- Estilo da camada de texto: sombra, contorno e caixa (`layers[].shadow`, `.outline` e `.box`, phases 5 e 20) ---
# Fonte única da allowlist, das faixas e dos padrões, lida pela validação, pelo grafo e por
# `capabilities`. Só a camada `text` aceita os três campos (em `image` e `video` valem as allowlists
# acima, que não os listam). Todos os valores em pixels são definidos na largura da full e a
# preview os escala pela mesma razão do `size_px` (ver `render/ffmpeg_graph.py`).
SHADOW_FIELDS = frozenset({"offset_x_px", "offset_y_px", "blur_px", "color", "opacity"})
"""Campos aceitos em `shadow`; qualquer outro é campo não permitido."""

SHADOW_REQUIRED_FIELDS = frozenset({"offset_x_px", "offset_y_px", "blur_px"})
"""Campos obrigatórios de `shadow`; `color` e `opacity` têm padrão."""

SHADOW_OFFSET_MIN = -100
SHADOW_OFFSET_MAX = 100
"""Faixa inteira de `offset_x_px` e `offset_y_px`; positivo desloca para a direita e para baixo."""

SHADOW_BLUR_MIN = 0
SHADOW_BLUR_MAX = 50
"""Faixa inteira de `blur_px`; 0 é uma sombra nítida e o valor é o raio de desfoque no sentido do CSS."""

SHADOW_OPACITY_MIN = 0.0
SHADOW_OPACITY_MAX = 1.0
DEFAULT_SHADOW_OPACITY = 0.5
DEFAULT_SHADOW_COLOR = "#000000"

OUTLINE_FIELDS = frozenset({"width_px", "color"})
"""Campos aceitos em `outline`."""

OUTLINE_REQUIRED_FIELDS = frozenset({"width_px"})
OUTLINE_WIDTH_MIN = 1
OUTLINE_WIDTH_MAX = 30
DEFAULT_OUTLINE_COLOR = "#000000"

BOX_FIELDS = frozenset({"color", "opacity", "padding_px", "mode"})
"""Campos aceitos em `box` (caixa de fundo da camada de texto e de `captions.style`); todos têm padrão, então `{}` vale."""

BOX_OPACITY_MIN = 0.0
BOX_OPACITY_MAX = 1.0
DEFAULT_BOX_OPACITY = 1.0
DEFAULT_BOX_COLOR = "#000000"
BOX_PADDING_MIN = 0
BOX_PADDING_MAX = 100
DEFAULT_BOX_PADDING_PX = 10
BOX_MODE_BLOCK = "block"
BOX_MODE_LINE = "line"
BOX_MODES = (BOX_MODE_BLOCK, BOX_MODE_LINE)
DEFAULT_BOX_MODE = BOX_MODE_BLOCK
"""`mode` da caixa (2.17.0): `block`, uma caixa com a largura da linha mais longa (o de antes), ou `line`, uma por linha."""
"""`padding_px` é a folga inteira nos quatro lados, definida na largura da full (a preview a escala como o `size_px`)."""

# --- Legendas ancoradas na fala da fonte (phase 6): contrato compartilhado com capabilities ---
CAPTIONS_FIELDS = frozenset({"style", "items"})
CAPTION_ITEM_FIELDS = frozenset({"source_id", "in_s", "out_s", "text"})
CAPTION_STYLE_FIELDS = frozenset({
    "font", "size_px", "color", "align", "shadow", "outline", "box", "x", "y", "width", "height"
})
MIN_CAPTION_ITEMS = 1
MAX_CAPTION_ITEMS = 2_000
MAX_CAPTION_TEXT_CHARS = 200
MAX_CAPTION_DURATION_SECONDS = 30.0
MIN_CAPTION_OCCURRENCE_SECONDS = 0.3
CAPTION_OVERLAP_TOLERANCE_SECONDS = 0.001
DEFAULT_CAPTION_ALIGN = "center"
DEFAULT_CAPTION_BOXES = {
    "16:9": {"x": 0.05, "y": 0.80, "width": 0.9, "height": 0.14},
    "9:16": {"x": 0.05, "y": 0.62, "width": 0.9, "height": 0.14},
    "1:1": {"x": 0.05, "y": 0.78, "width": 0.9, "height": 0.14},
    "4:5": {"x": 0.05, "y": 0.78, "width": 0.9, "height": 0.14},
}
"""Caixas normalizadas; no retrato a base evita a interface de Shorts e Reels.

Com `profile.letterbox` a caixa do 16:9 é reescalada para a área visível (`letterbox_visible_box`).
"""

AUDIO_PROCESSING_FIELDS = frozenset({"normalize_loudness", "target_lufs", "limiter", "ducking", "filter"})
LIMITER_FIELDS = frozenset({"enabled", "ceiling_dbfs"})

# --- Ducking da música sob a fala (`audio_processing.ducking`, phase 19) ---
# Fonte única dos campos, das faixas e dos padrões, lida pela validação (e por `capabilities`). `false` ou ausente é o
# plano da 2.11.0; o objeto (inclusive `{}`) liga o ducking e os campos ausentes valem `DUCKING_DEFAULTS`.
DUCKING_FIELDS = frozenset({"reduction_db", "attack_s", "release_s"})
DUCKING_DEFAULTS = {"reduction_db": -12.0, "attack_s": 0.1, "release_s": 0.6}
"""Redução da música (dB, negativa), tempo de descida e tempo de subida (s) quando o campo não é declarado."""

DUCKING_RANGES = {"reduction_db": (-40.0, 0.0), "attack_s": (0.01, 2.0), "release_s": (0.05, 5.0)}
"""Faixa fechada aceita de cada campo, `(mínimo, máximo)`."""

SOURCE_KINDS = frozenset({"video", "audio", "image"})
FIT_MODES = frozenset({"preserve", "contain", "crop"})
AUDIO_MODES = frozenset({"keep", "mute", "replace", "mix"})
LAYER_TYPES = frozenset({"text", "image", "video"})
LAYER_FIT_MODES = frozenset({"contain", "crop"})
CUT_TYPES = frozenset({"j", "l"})
TEXT_ALIGNS = frozenset({"left", "center", "right"})


def aspect_ratio_value(aspect_ratio: str) -> float:
    """Converte uma proporção da allowlist em largura/altura para comparar com a de uma fonte."""

    width, height = ASPECT_RATIO_TERMS[aspect_ratio]
    return width / height


def canvas_dimensions(
    aspect_ratio: str,
    source_width: int,
    max_width: int | None,
    *,
    final: bool,
) -> tuple[int, int]:
    """Devolve (largura, altura) do canvas da preview (`final=False`) ou da full (`final=True`).

    Fonte única do tamanho de saída, lida por `plan validate` (`data.profile.full_*`), pelo render
    e, na T4, por `capabilities`. As proporções 9:16, 1:1 e 4:5 têm tamanho fixo de plataforma. O
    16:9 mantém a regra vigente: largura da primeira fonte de vídeo limitada por `max_width`
    (teto da preview ou `max_full_width`) e sem upscale. A preview alinha a 32 (`width * 9 // 16`
    exato e par). A full usa o canvas legado, alinhado a 16 com altura reduzida a par, sempre que a
    razão dele fica dentro de `LANDSCAPE_RATIO_TOLERANCE` (o MP4 seria aceito, então a full segue
    idêntica à de antes); só onde ele seria recusado (larguras múltiplas ímpares de 16 como 1200,
    cuja altura ímpar tira a razão da tolerância) usa o alinhamento 32 de fallback, com altura
    exata. Fonte menor que 32 pixels de largura gera canvas 0x0 (recusado antes do grafo).
    `max_width` só é lido no 16:9; as demais proporções o ignoram.
    """

    fixed = FIXED_CANVAS_DIMENSIONS.get(aspect_ratio)
    if fixed is not None:
        return fixed["full" if final else "preview"]
    width = min(source_width, max_width)
    if not final:
        width -= width % PREVIEW_WIDTH_ALIGNMENT
        return width, width * 9 // 16
    # ponytail: a regra legada da full é mantida porque a full 16:9 de todo plano v2 válido deve
    # continuar a mesma (decisão 14), embora deixe a razão até 0,001 fora do 16:9 exato (3184x1790);
    # unificar tudo em largura múltipla de 32 numa versão major.
    legacy_width = width - width % FULL_WIDTH_ALIGNMENT
    legacy_height = legacy_width * 9 // 16
    legacy_height -= legacy_height % 2
    if (
        legacy_height >= 2
        and abs(legacy_width / legacy_height - 16 / 9) <= LANDSCAPE_RATIO_TOLERANCE
    ):
        return legacy_width, legacy_height
    # Largura múltipla de 32: `* 9 // 16` é exato (18 por bloco de 32) e a altura já é par.
    width -= width % FULL_FALLBACK_WIDTH_ALIGNMENT
    return width, width * 9 // 16


def plan_error(message: str) -> CliError:
    """Cria o único erro público usado para qualquer inconsistência do plano."""

    return CliError(code="PLAN_INVALID", message=message, exit_code=EXIT_CODES["STATE"])


def require_object(value: Any, location: str) -> dict[str, Any]:
    """Garante que um trecho do JSON seja objeto antes de acessar suas chaves."""

    if not isinstance(value, dict):
        raise plan_error(f"O campo {location} deve ser um objeto JSON.")
    return value


def require_array(value: Any, location: str) -> list[Any]:
    """Garante que um trecho do JSON seja uma lista antes de iterar seus itens."""

    if not isinstance(value, list):
        raise plan_error(f"O campo {location} deve ser uma lista JSON.")
    return value


def reject_unknown_fields(
    value: Mapping[str, Any], allowed: Iterable[str], location: str
) -> None:
    """Rejeita campos não documentados para impedir parâmetros silenciosamente ignorados."""

    unknown = set(value) - set(allowed)
    if unknown:
        raise plan_error(f"O plano contém campo não permitido em {location}.")
