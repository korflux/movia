"""Construção determinística do grafo de filtros usado pela preview, pela full e pelo render ao vivo."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
import math
import re
import textwrap
from typing import Any

from ..plan.validation import color_active
from ..plan.schema import (
    BOX_MODE_LINE,
    GRAIN_SEED,
    HDR_TONEMAP_OPERATOR,
    HDR_TONEMAP_REFERENCE_NITS,
    LETTERBOX_ASPECT_RATIO,
    LETTERBOX_RATIO_TERMS,
    vignette_angle_rad,
)
from . import glyphs
from .windows import DecodeWindow, TimeWindow, plan_decode_windows, remaining_reads, track_in_s


MIN_LIMITER_DBFS = 20 * math.log10(0.0625)
"""Menor teto representável diretamente pelo filtro `alimiter` do FFmpeg."""

LIMITER_MARGIN_DB = 4.0
"""Margem interna fixa do limiter: ele trabalha em `teto - LIMITER_MARGIN_DB`, e o teto do plano é o do MP4 já em AAC.

O `alimiter` fecha o pico real do PCM, mas o encoder AAC devolve picos acima do PCM que recebeu, em pontos imprevisíveis
(`ebur128=peak=true`, sobreamostragem 4x). Medido na phase 10 numa fixture de transientes e nos episódios de referência,
com os argumentos da full (AAC 192k) e da preview (AAC 128k): com esta margem o pico real do MP4 ficou sempre igual ou
abaixo do teto; sem ela passou até 2,6 dB, e o excesso do AAC sobre o PCM chegou a 4 dB. Com o limiter muito empurrado
(ganho de +30 dB no S04E44, phase 15) o excesso chegou a 5 dB; a malha de `render/loudness.py` confere o pico do AAC e
rebaixa o ganho.

Custo de sonoridade, medido na phase 15 no mix real do S04E44 (sem normalização nem limiter: -23,4 LUFS integrada, pico
real -0,2 dBFS, LRA 16,5): a cadeia antiga (`loudnorm` dinâmico antes do limiter) entregava 2,2 a 4,4 LU abaixo do alvo;
com um ganho estático antes do limiter, o limiter custa cerca de 1,5 LU em -12 LUFS antes da correção. O ganho estático
da timeline é medido em malha fechada (`render/loudness.py`) e compensa esse custo, mas também é rebaixado quando o pico
real do AAC passa do teto: com alvo -9 e teto -2,5 a full saiu em -13,1 LUFS (pico real -4,5 dBFS, ganho 24,94 dB),
com o aviso. O alvo que o limiter não alcança fica abaixo dele num valor que depende do material e do pico do AAC, sem
platô fixo.
"""
# ponytail: com normalização a full e a preview têm o pico do AAC 192k conferido pela malha (`render/loudness.py`); sem
# `normalize_loudness` a margem é só garantia empírica (excesso do AAC 128k de até 4 dB nos episódios medidos), trocar por
# laço fechado também sem normalização se surgir pico acima do teto.

AUDIO_GAIN_MIN_DB = -30.0
AUDIO_GAIN_MAX_DB = 30.0
"""Faixa aceita para o ganho estático de normalização (decisão 5 da phase 15): fora dela, ou não finito, o valor é
recusado em `validated_audio_gain_db` e nunca vira filtro do FFmpeg (um cache adulterado não injeta número no grafo)."""

LIMITER_OVERSAMPLE_RATE_HZ = 192_000
"""Taxa em que o `alimiter` mede e limita (4x os 48 kHz da montagem): o pico entre amostras vira pico de amostra."""

MIXED_AUDIO_RATE_HZ = 48_000
"""Taxa da montagem de áudio (toda trilha passa por `aresample=48000`) e a que o encoder AAC recebe."""

SAMPLE_COUNT_TIMESTAMPS = "asetpts=round(N/SR/TB)"
"""Refaz o timestamp de cada quadro de áudio pela contagem de amostras (`N`) na taxa do quadro (`SR`) e na base (`TB`).

O `round` não é enfeite: o avaliador do FFmpeg converte o resultado para inteiro por truncamento, e `(N/SR)/TB` pode
sair como `N - 1e-11` (com `N` de 98.032 e 48 kHz, por exemplo), que vira `N - 1`: sem o `round` um limiter sozinho
produzia passos de 1.023 e 1.025 amostras (3 pares em 120 s), e `ui.review.scan_audio_fragments` recusa o `tfdt`
que recua. Medido na phase 10 com o fluxo contínuo de produção.
"""

SHADOW_SIGMA_PER_BLUR_PX = 0.5
"""Sigma do `gblur` por pixel de `blur_px`: `blur_px` é o raio de desfoque no sentido do CSS
(`box-shadow`), cujo desvio padrão gaussiano é metade dele."""

TEXT_SURFACE_TAIL_S = 3 / 25
"""Cauda da superfície de texto: três quadros da grade de 25 quadros por segundo somados à duração do `trim`.

A superfície (`_text_layer_filter`) é um quadro repetido na grade de 25, e o `overlay` com `eof_action=pass` mostra o
último quadro dela só no instante dele. Para o texto cobrir todo quadro de saída com tempo menor que `end_s`, em
qualquer taxa, esse último quadro tem de estar em `end_s` ou depois. O `trim=duration` guarda `floor(25 * duração)`
quadros a partir de `floor(25 * início)`; os dois pisos e o índice do último quadro (a contagem menos um) tiram até três
quadros de 25 do alcance, e a cauda os devolve. Medido varrendo 76 combinações de início e fim em sete taxas (25, 29,97,
30, 24000/1001, 50, 60 e 120): com um quadro de cauda (o valor anterior) o texto terminava um quadro de saída antes em
todas elas, até a 25; com dois ainda falhava uma combinação a 120; com três, nenhuma. Os quadros a mais não aparecem: o
`enable` do `overlay` corta o texto em `end_s`.
"""


@dataclass(frozen=True)
class FfmpegGraph:
    """Descreve o grafo e os labels que o comando FFmpeg deve mapear."""

    filter_complex: str
    video_label: str
    audio_label: str | None
    input_source_ids: tuple[str, ...]
    """Fonte de cada entrada do FFmpeg, na ordem dos `-i`; repete o id quando a fonte tem janelas."""
    has_audio: bool
    input_windows: tuple[DecodeWindow | None, ...] = ()
    """Janela de cada entrada (paralela a `input_source_ids`); vazio ou `None` é leitura completa sem `-ss`."""


class _GraphInputs:
    """Resolve qual entrada do FFmpeg lê um recorte de fonte e quanto o grafo deve deslocá-lo.

    Sem janelas cada fonte tem uma entrada e deslocamento zero, o que reproduz o grafo
    anterior byte a byte. Com janelas, o recorte usa a janela que contém seu `in_s`;
    o planejador garante que todo recorte cabe inteiro numa única janela.
    """

    def __init__(
        self,
        source_order: tuple[str, ...],
        windows: Mapping[str, tuple[DecodeWindow, ...]],
    ) -> None:
        self.source_ids: list[str] = []
        self.windows: list[DecodeWindow | None] = []
        self._first_index: dict[str, int] = {}
        self._starts: dict[str, list[float]] = {}
        self._seeks: dict[str, list[float]] = {}
        for source_id in source_order:
            self._first_index[source_id] = len(self.source_ids)
            source_windows = windows.get(source_id, ())
            self._starts[source_id] = [window.start_s for window in source_windows]
            self._seeks[source_id] = [window.seek_s for window in source_windows]
            for window in source_windows or (None,):
                self.source_ids.append(source_id)
                self.windows.append(window)

    def locate(self, source_id: str, in_s: object) -> tuple[int, float]:
        """Devolve o índice da entrada e o instante de seek da janela a subtrair dos tempos do recorte.

        A janela é escolhida pelo primeiro uso (`start_s`), mas o deslocamento é o `seek_s` do
        `-ss` da entrada, que recua o pre-roll de áudio antes dele (ver `render/windows.py`).
        """

        first = self._first_index[source_id]
        starts = self._starts[source_id]
        if not starts:
            return first, 0.0
        position = bisect_right(starts, float(in_s) + 0.000001) - 1
        if position < 0:
            raise ValueError("recorte fora das janelas de decode da fonte")
        return first + position, self._seeks[source_id][position]


def _number(value: object) -> str:
    """Formata números do plano sem notação instável ou valores não finitos."""

    number = float(value)
    if not math.isfinite(number):
        raise ValueError("número de filtro não finito")
    if abs(number) < 0.0000005:
        number = 0.0
    return f"{number:.6f}".rstrip("0").rstrip(".") or "0"


def validated_audio_gain_db(value: object) -> float:
    """Devolve o ganho estático de normalização como `float`, ou levanta `ValueError` se não for um número seguro.

    Aceita só número real (nem `bool`) finito entre `AUDIO_GAIN_MIN_DB` e `AUDIO_GAIN_MAX_DB`. É a única porta do ganho
    para o grafo (`_audio_processing_filters`) e para quem lê o valor de um arquivo (`render/loudness.py`).
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("ganho de áudio inválido")
    gain = float(value)
    if not math.isfinite(gain) or not AUDIO_GAIN_MIN_DB <= gain <= AUDIO_GAIN_MAX_DB:
        raise ValueError("ganho de áudio fora da faixa permitida")
    return gain


def _precise_number(value: float) -> str:
    """Formata um instante calculado (não do plano) com 12 casas, sem o arredondamento de 6 de `_number`.

    O T de um render ao vivo cai na grade de quadros (`n / fps`, como 1,0333...), e arredondá-lo a
    microssegundos deslocaria o relógio global e o corte das superfícies de texto o suficiente para
    um quadro de borda de camada (`enable` em `t >= start`) trocar de lado; 12 casas deixam o erro
    abaixo de 1e-12 s.
    """

    number = float(value)
    if not math.isfinite(number):
        raise ValueError("número de filtro não finito")
    return f"{number:.12f}".rstrip("0").rstrip(".") or "0"


def _escape_filter_value(value: str) -> str:
    """Escapa texto e nomes de fonte para que não alterem a sintaxe do filtro."""

    escaped: list[str] = []
    for character in value.replace("\r\n", "\n").replace("\r", "\n"):
        if character == "\n":
            escaped.append("\n")
        elif character == "'":
            # Há dois parsers: o grafo deve entregar \\' ao parser de opções do filtro.
            # Uma única barra faria a aspa engolir `expansion=none` como parte do texto.
            escaped.append("'\\\\\\''")
        elif character in {"\\", ":", ",", ";", "[", "]"}:
            escaped.append(f"\\{character}")
        else:
            escaped.append(character)
    return "".join(escaped)


# --- Cor da fonte: faixa cheia, LUT de conversão, look e marcação BT.709/tv (phase 21) ---
# Regra única para revisão, preview e full: todas chamam `build_ffmpeg_graph`. Só age com cor ativa
# (`plan.validation.color_active`: `look`, fonte com `input_lut` usada ou fonte em faixa cheia usada); sem ela nenhum
# filtro abaixo entra e o grafo é o da 2.13.0, byte a byte (`tests/test_color_preservation.py`).

COLOR_WORKING_FORMAT = "gbrp10le"
"""Formato em que as LUTs e a mistura do look rodam: RGB planar de 10 bits (`lut3d` o aceita e `mix` mistura as duas
ramas no mesmo formato, 8 ou 10 bits de fonte)."""

COLOR_RETURN_FORMAT = "yuv420p10le"
"""Formato a que o ramo volta depois das LUTs; o `format=yuv420p` que fecha todo ramo leva aos 8 bits da saída, como já
faz com a fonte HEVC de 10 bits."""

COLOR_MARK = "setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709"
"""Marca BT.709/tv no fim do vídeo; o encoder grava a marca no MP4. Só com cor ativa (decisão 3 da phase 21)."""


SCALE_COLOR_MATRICES = {
    "bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470", "fcc": "fcc", "smpte240m": "smpte240m",
    "bt2020nc": "bt2020", "bt2020c": "bt2020",
}
"""Nome que o `scale` usa em `in_color_matrix` para cada `color_space` do FFprobe; qualquer outro valor, e a fonte sem
marcação, vale BT.709 (decisão 1 da phase 21). A matriz é sempre explícita: sem marcação o `scale` automático que o
`format` insere lê o quadro como BT.601 (medido com FFmpeg 9.0.1: a inversão de um patch vermelho saía 14 unidades de Y
acima do esperado), e com a fonte marcada BT.709 o automático e o explícito dão o mesmo quadro. O ida e volta de uma LUT
identidade não revela o erro, porque a mesma matriz errada entra e sai."""


TONEMAP_INPUT_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
TONEMAP_INPUT_PRIMARIES = frozenset({"bt2020", "bt709"})
TONEMAP_INPUT_MATRICES = frozenset({"bt2020nc", "bt2020c", "bt709"})
TONEMAP_INPUT_DEFAULTS = ("smpte2084", "bt2020", "bt2020nc")
"""Allowlist dos valores de cor do FFprobe que entram no `zscale` do tone mapping, e o padrão de cada um (PQ BT.2020) para a
fonte HDR que só se declara pelo side data. Qualquer valor fora da lista vira o padrão: nada de fora chega ao grafo cru."""


@dataclass(frozen=True)
class _SourceColor:
    """Cor de uma fonte de vídeo para o grafo: faixa cheia, matriz de entrada do `scale`, `input_lut` resolvido e, numa
    fonte HDR com tone mapping, `(transferência, primárias, matriz, faixa)` de entrada do `zscale`."""

    full_range: bool
    matrix: str
    lut_path: str | None
    tonemap_in: tuple[str, str, str, str] | None = None


def _tonemap_input(record: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """Entrada do `zscale` do tone mapping pelo registro da fonte, valor a valor pela allowlist (`TONEMAP_INPUT_*`)."""

    transfer, primaries, matrix = TONEMAP_INPUT_DEFAULTS
    value = str(record.get("color_transfer"))
    transfer = value if value in TONEMAP_INPUT_TRANSFERS else transfer
    value = str(record.get("color_primaries"))
    primaries = value if value in TONEMAP_INPUT_PRIMARIES else primaries
    value = str(record.get("color_space"))
    matrix = value if value in TONEMAP_INPUT_MATRICES else matrix
    return transfer, primaries, matrix, "pc" if record.get("color_range") == "pc" else "tv"


def _tonemap_filters(tonemap_in: tuple[str, str, str, str]) -> list[str]:
    """Tone mapping HDR para SDR BT.709 (2.17.0): luz linear, primárias BT.709, `tonemap` e volta a BT.709, em RGB.

    Termina em `COLOR_WORKING_FORMAT` (RGB de 10 bits), o mesmo ponto em que a LUT de conversão termina, então o `look` e
    a volta a YUV de faixa de TV de `_segment_color_filters` seguem iguais. `desat=0` mantém a saturação dos realces.
    """

    transfer, primaries, matrix, color_range = tonemap_in
    return [
        f"zscale=tin={transfer}:pin={primaries}:min={matrix}:rin={color_range}:t=linear:npl={HDR_TONEMAP_REFERENCE_NITS}",
        "format=gbrpf32le",
        "zscale=p=bt709",
        f"tonemap=tonemap={HDR_TONEMAP_OPERATOR}:desat=0",
        "zscale=t=bt709:m=bt709:r=tv",
        f"format={COLOR_WORKING_FORMAT}",
    ]


def _color_sources(document: Mapping[str, Any], validation: Mapping[str, Any]) -> dict[str, _SourceColor]:
    """Cor de cada fonte `kind: "video"` quando o plano tem cor ativa; `{}` sem cor ativa (grafo da 2.13.0).

    A faixa e a matriz vêm do registro da fonte (`color_range` `pc`, `color_space` ausente) e o `input_lut` do plano,
    resolvido em `validation["_resolved_lut_files"]`. Fonte de imagem e de áudio nunca entram.
    """

    if not color_active(validation):
        return {}
    records = {str(record["id"]): record for record in validation["sources"]}
    luts = validation.get("_resolved_lut_files", {})
    colors: dict[str, _SourceColor] = {}
    for source in document["sources"]:
        if source.get("kind") != "video":
            continue
        record = records[str(source["id"])]
        declared = source.get("input_lut")
        lut_path = luts.get(declared) if declared is not None else None
        if declared is not None and not isinstance(lut_path, str):
            raise ValueError("arquivo de LUT não resolvido")
        colors[str(source["id"])] = _SourceColor(
            full_range=record.get("color_range") == "pc",
            matrix=SCALE_COLOR_MATRICES.get(str(record.get("color_space")), "bt709"),
            lut_path=lut_path,
            tonemap_in=_tonemap_input(record) if record.get("tonemap") else None,
        )
    return colors


def _segment_look(timeline_segment: Mapping[str, Any], validation: Mapping[str, Any]) -> tuple[str, float] | None:
    """`(caminho do .cube, intensidade)` do `look` do segmento; `None` sem look ou com intensidade 0 (o mesmo que sem look).

    Lê o `look` normalizado da timeline (o padrão de `intensity` já aplicado) e o `.cube` de `_resolved_lut_files`.
    """

    look = timeline_segment.get("look")
    if look is None or float(look["intensity"]) <= 0:
        return None
    path = validation.get("_resolved_lut_files", {}).get(look["path"])
    if not isinstance(path, str):
        raise ValueError("arquivo de LUT não resolvido")
    return path, float(look["intensity"])


def _lut3d(path: str) -> str:
    """Filtro `lut3d` do `.cube`, com o caminho escapado entre aspas como o `fontfile` (provado em `tests/test_color_probe.py`)."""

    return f"lut3d=file='{_escape_filter_value(path)}'"


def _input_color_params(color: _SourceColor | None) -> list[str]:
    """Parâmetros de entrada do `scale` que a passagem a RGB precisa: a matriz da fonte e, se cheia, a faixa `pc`."""

    if color is None:
        return []
    return [f"in_color_matrix={color.matrix}", *(["in_range=pc"] if color.full_range else [])]


def _segment_color_filters(
    color: _SourceColor | None, look: tuple[str, float] | None
) -> tuple[list[str], tuple[str, str, str] | None, list[str]]:
    """Filtros de cor de um segmento: `(início, mistura, fim)`, na ordem faixa ou LUT de conversão, look, volta ao YUV.

    - Sem LUT nem look: só a faixa cheia vira faixa de TV (`scale=in_range=pc:out_range=tv`; o `format=yuv420p` sozinho
      não converte a faixa) e o resto fica vazio.
    - Fonte HDR com tone mapping (2.17.0): o início é `_tonemap_filters` (até RGB de 10 bits BT.709), depois o look e a
      volta a YUV como abaixo.
    - Com LUT de conversão ou look: o quadro vai para RGB de 10 bits (com a faixa e a matriz da fonte), passa pela LUT de
      conversão e pelo look, e volta a YUV de faixa de TV com a matriz BT.709. Look de intensidade 1 é um `lut3d` a mais
      no início; de 0 a 1 exclusivo é a `mistura` `(arquivo, peso do original, peso do look)`, que o chamador monta com
      `split`, `lut3d` e `mix` (o look é aplicado a uma cópia e as duas são misturadas); 0 não chega aqui (`_segment_look`).
    """

    lut_path = color.lut_path if color is not None else None
    tonemap_in = color.tonemap_in if color is not None else None
    if lut_path is None and look is None and tonemap_in is None:
        return (["scale=in_range=pc:out_range=tv"] if color is not None and color.full_range else []), None, []
    head: list[str] = []
    if tonemap_in is not None:
        # Fonte HDR com tone mapping (nunca tem LUT de conversão: `_mark_tonemapped_sources`); a faixa e a matriz de
        # entrada vão no próprio `zscale`.
        head.extend(_tonemap_filters(tonemap_in))
    else:
        params = _input_color_params(color)
        if params:
            head.append(f"scale={':'.join(params)}")
        head.append(f"format={COLOR_WORKING_FORMAT}")
    if lut_path is not None:
        head.append(_lut3d(lut_path))
    mix = None
    if look is not None:
        path, intensity = look
        if intensity >= 1:
            head.append(_lut3d(path))
        else:
            mix = (path, _number(1 - intensity), _number(intensity))
    return head, mix, ["scale=out_color_matrix=bt709:out_range=tv", f"format={COLOR_RETURN_FORMAT}"]


def _layer_color_filters(color: _SourceColor | None) -> str:
    """Filtros de cor da camada de vídeo, antes do `format=rgba` e do dimensionamento: faixa cheia e LUT de conversão.

    O look é do segmento e não existe na camada. A LUT roda depois de `format=rgba` (`lut3d` preserva o alfa), então a
    matriz e a faixa entram no `scale` que antecede a conversão; sem faixa cheia nem LUT o texto é vazio e a camada é a
    anterior.
    """

    if color is not None and color.tonemap_in is not None:
        # Camada de vídeo HDR: o mesmo tone mapping do segmento, antes do `format=rgba`.
        return ",".join(_tonemap_filters(color.tonemap_in)) + ","
    if color is None or (not color.full_range and color.lut_path is None):
        return ""
    params = _input_color_params(color)
    return f"scale={':'.join(params)}," if params else ""


def _layer_text(value: str, *, wrap: bool, size_px: int, box_width: int, font_file: str | None = None) -> str:
    """Quebra linhas pela largura da caixa, preservando quebras explícitas.

    `size_px` e `box_width` são sempre os da full (referência do plano, decisão 11 da phase 5):
    a preview escala só o corpo da fonte (`_scaled_font_size`) e quebra nos mesmos pontos da full.
    Com `font_file` (2.17.0) a largura de cada trecho é a real da fonte (`render/glyphs.py`, soma dos avanços dos glifos),
    então palavras largas e estreitas quebram onde de fato deixam de caber; sem ele, ou com uma fonte que o fontTools não
    lê, vale a largura média de antes (`glyphs.AVERAGE_CHARACTER_EM`).
    """

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if not wrap:
        return normalized

    metrics = glyphs.font_metrics(font_file)
    if metrics is not None:
        return "\n".join(
            wrapped
            for line in normalized.split("\n")
            for wrapped in glyphs.wrap_by_width(line, box_width, lambda text: metrics.width(text, size_px))
        )
    character_width = max(1.0, size_px * glyphs.AVERAGE_CHARACTER_EM)
    max_characters = max(1, int(box_width / character_width))
    lines: list[str] = []
    for line in normalized.split("\n"):
        lines.extend(
            textwrap.wrap(
                line,
                width=max_characters,
                break_long_words=True,
                break_on_hyphens=False,
            )
            or [""]
        )
    return "\n".join(lines)


def _clock_shift(offset_s: float) -> str:
    """Expressão do `setpts` que soma `offset_s` segundos ao relógio do fluxo, em ticks inteiros.

    `round` porque o `setpts` converte o resultado para inteiro sem arredondar: `3/TB` pode sair
    74,99999999999999 e perder um tick. O render ao vivo usa isto para que o `t` de `motion` e `reframe` seja, quadro a
    quadro, o mesmo número (`pts` inteiro vezes a base de tempo) que a full calcula, em vez de um
    `t + avanço` que difere dele no último bit de ponto flutuante e move um pixel de borda.
    """

    return f"round({_precise_number(offset_s)}/TB)"


def _linear_motion_expression(start: object, end: object, duration: float) -> str:
    """Gera uma expressão FFmpeg de interpolação linear pelo tempo local do segmento."""

    progress = f"min(1\\,max(0\\,t/{_number(duration)}))"
    return f"({_number(start)}+({_number(end)}-{_number(start)})*{progress})"


BACKGROUND_SLACK_FRAMES = 2
"""Quadros a mais no canvas preto de `motion` e `reframe` (2.25.0), para o `overlay` terminar pela imagem, não pelo canvas.

Com o canvas da duração exata do segmento, o `overlay` com `shortest=1` descartava o último quadro quando o canvas
acabava junto com a imagem (medido: segmento de 100 quadros saía com 99 na full, e a grade repetia o 99º). Com folga, o
fim é o da imagem (com o quadro clonado da base, `_video_segment_filter`), e a grade do plano corta o que sobra.
"""


def _scaled_overlay_graph(
    input_label: str,
    *,
    scale_options: str,
    overlay_x: str,
    overlay_y: str,
    segment_index: int,
    segment_duration: float,
    frame_rate: float | None,
    canvas_width: int,
    canvas_height: int,
    clock_offset_s: float = 0.0,
) -> tuple[str, str]:
    """Escala o quadro e o posiciona num canvas preto do tamanho da saída (base de `motion` e `reframe`).

    O overlay recorta o que excede o canvas e preenche com preto o que falta. Ele avalia `x`/`y`
    a cada quadro com o tamanho do quadro escalado (`w`/`h`) e o tempo `t` do canvas, que nasce em
    zero no início do segmento, então a posição acompanha um `scale` de tamanho variável. Os rótulos
    `m{segmento}s|b|p` são exclusivos do segmento, que nunca tem `motion` e `reframe` juntos.

    `clock_offset_s` é o avanço do render ao vivo dentro do segmento: o fluxo escalado já chega com o
    relógio adiantado (`_video_segment_filter`) e o do canvas é adiantado aqui pelo mesmo valor, em
    ticks inteiros, então o `t` das expressões é o do segmento inteiro e o overlay sai com o relógio
    zerado de volta, como o de qualquer outro segmento. Sem avanço o grafo é o de sempre.
    """

    rate = _number(frame_rate if frame_rate and frame_rate > 0 else 25.0)
    scaled_label = f"m{segment_index}s"
    background_label = f"m{segment_index}b"
    output_label = f"m{segment_index}p"
    shifted = clock_offset_s > 0
    background_clock = f",setpts=PTS+{_clock_shift(clock_offset_s)}" if shifted else ""
    overlay_label = f"m{segment_index}o" if shifted else output_label
    parts = [
        f"[{input_label}]scale={scale_options}[{scaled_label}]",
        (
            f"color=c=black:s={canvas_width}x{canvas_height}:r={rate}:"
            f"d={_number(segment_duration + BACKGROUND_SLACK_FRAMES / float(rate))}{background_clock}[{background_label}]"
        ),
        (
            f"[{background_label}][{scaled_label}]overlay="
            f"x={overlay_x}:y={overlay_y}:eval=frame:shortest=1"
            f"[{overlay_label}]"
        ),
    ]
    if shifted:
        parts.append(f"[{overlay_label}]setpts=PTS-STARTPTS[{output_label}]")
    return ";".join(parts), output_label


def _motion_filter_graph(
    input_label: str,
    motion: Mapping[str, Any],
    *,
    segment_index: int,
    segment_duration: float,
    frame_rate: float | None,
    canvas_width: int,
    canvas_height: int,
    clock_offset_s: float = 0.0,
) -> tuple[str, str]:
    """Transforma o quadro normalizado e retorna o grafo com canvas preto do tamanho da saída."""

    start = motion["from"]
    end = motion["to"]
    focal_x = _linear_motion_expression(start["x"], end["x"], segment_duration)
    focal_y = _linear_motion_expression(start["y"], end["y"], segment_duration)
    zoom = _linear_motion_expression(start["zoom"], end["zoom"], segment_duration)
    scaled_width = f"trunc(iw*{zoom}/2)*2"
    scaled_height = f"trunc(ih*{zoom}/2)*2"
    # A imagem escalada é posicionada em (W-w)*fx dentro do próprio canvas de saída; o overlay
    # recorta o que excede (zoom > 1) e preenche com preto o que falta (zoom < 1). Antes o quadro
    # era composto num canvas preto 4x maior e recortado depois, o que custava ~16x mais por frame
    # para chegar à mesma posição.
    # ponytail: `scale eval=frame` recria o scaler a cada frame (~8 ms/frame em 1080p, o maior custo
    # do render com movimento), trocar por um caminho sem reinicialização se o zoom animado dominar o tempo.
    return _scaled_overlay_graph(
        input_label,
        scale_options=f"w={scaled_width}:h={scaled_height}:eval=frame",
        overlay_x=f"(W-w)*{focal_x}",
        overlay_y=f"(H-h)*{focal_y}",
        segment_index=segment_index,
        segment_duration=segment_duration,
        frame_rate=frame_rate,
        canvas_width=canvas_width,
        canvas_height=canvas_height,
        clock_offset_s=clock_offset_s,
    )


def _reframe_position_statements(keyframes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Instruções FFmpeg que deixam na memória 0 a posição `s(t)` no espaço dos keyframes.

    `s` vale `i` no keyframe `i` e `i + e(p)` no trecho entre `i` e `i+1`, onde `p` é o progresso
    de 0 a 1 do trecho e `e` é a curva do `interpolation` do keyframe inicial (`ease` é
    `3p² - 2p³`, `linear` é `p`). Cada eixo vira uma soma plana de `delta * clip(s - j, 0, 1)`
    (`_reframe_axis`), então `s` é calculado uma vez por expressão e a profundidade do parser
    nunca cresce com o número de keyframes. Antes do primeiro e depois do último keyframe `s`
    satura em `0` e `m - 1`, o que mantém o estado do primeiro e do último.

    `st(0,u)` soma o progresso linear de cada trecho (`u = i + p`); com algum `ease`, a parte
    inteira `i` e a fração `p` vêm de `floor(u)`, e a fração é remodelada na memória 2. Com todos
    `ease` o remodelado é `p²(3-2p)`; com mistura, `p + w*p(1-p)(2p-1)`, em que `w` é 1 nos trechos
    `ease` (escolhendo o menor dos dois conjuntos de índices para o texto ficar curto). A forma
    contínua em `u` inteiro (a curva vale 0 e 1 nas pontas) torna o resultado exato mesmo quando o
    arredondamento deixa `u` um ulp abaixo do inteiro.
    """

    spans = [
        f"clip((t-{_number(first['t_s'])})/{_number(second['t_s'] - first['t_s'])},0,1)"
        for first, second in zip(keyframes, keyframes[1:])
    ]
    statements = [f"st(0,{'+'.join(spans)})"]
    eased = [index for index, item in enumerate(keyframes[:-1]) if item["interpolation"] == "ease"]
    if not eased:
        return statements
    statements.extend(["st(1,floor(ld(0)))", "st(2,ld(0)-ld(1))"])
    if len(eased) == len(spans):
        shaped = "ld(2)*ld(2)*(3-2*ld(2))"
    else:
        linear = [index for index in range(len(spans)) if index not in eased]
        if len(eased) <= len(linear):
            weight = "+".join(f"eq(ld(1),{index})" for index in eased)
        else:
            weight = "1-(" + "+".join(f"eq(ld(1),{index})" for index in linear) + ")"
        shaped = f"ld(2)+({weight})*ld(2)*(1-ld(2))*(2*ld(2)-1)"
    statements.append(f"st(0,ld(1)+{shaped})")
    return statements


def _reframe_axis(keyframes: Sequence[Mapping[str, Any]], axis: str) -> tuple[str, bool]:
    """Expressão de um eixo (`x`, `y` ou `zoom`) em função de `s` e se ele varia ao longo do segmento.

    O valor é o do primeiro keyframe mais, para cada trecho com variação, `delta * clip(s - j, 0, 1)`;
    trechos sem variação não geram termo, e um eixo que não varia é só uma constante e dispensa `s`.
    Os números passam por `_number`, o único formatador de valores do plano no grafo.
    """

    values = [item[axis] for item in keyframes]
    expression = _number(values[0])
    animated = False
    for index, (first, second) in enumerate(zip(values, values[1:])):
        delta = second - first
        if delta == 0:
            continue
        animated = True
        position = "ld(0)" if index == 0 else f"ld(0)-{index}"
        sign = "+" if delta > 0 else "-"
        expression += f"{sign}{_number(abs(delta))}*clip({position},0,1)"
    return expression, animated


def _reframe_filter_graph(
    input_label: str,
    keyframes: Sequence[Mapping[str, Any]],
    *,
    segment_index: int,
    segment_duration: float,
    frame_rate: float | None,
    canvas_width: int,
    canvas_height: int,
    clock_offset_s: float = 0.0,
) -> tuple[str, str]:
    """Recorta o quadro original na proporção do canvas conforme os keyframes de `reframe`.

    O quadro inteiro é escalado para que o recorte do `zoom` do instante preencha exatamente a
    largura do canvas, e o canvas é posicionado sobre ele com o ponto `(x, y)` no centro, encostado
    na borda quando o centro levaria o recorte para fora (nunca aparece preto, pois o quadro
    escalado nunca é menor que o canvas). Escalar primeiro e posicionar depois dá precisão de pixel
    da saída, e não da fonte, e as expressões só usam `iw`/`ih`/`w`/`h` e coordenadas normalizadas,
    então valem igualmente para o original e para o proxy reduzido da preview.

    - Maior recorte da proporção do canvas que cabe na fonte (zoom 1.0): `min(iw, ih*cw/ch)` de
      largura. Fator de escala `cw*zoom/essa largura`; a altura vem de `h=-2` (par, mais próxima).
    - A largura escalada usa `ceil(x/2 - 0.001)*2`: nunca fica abaixo do canvas por arredondamento
      (o que abriria uma faixa preta) e ignora o ruído de ponto flutuante de um valor já par.
    - `t` é o tempo desde o início do segmento (após `trim`/`setpts`), igual com e sem janela de decode;
      num render ao vivo que começa dentro do segmento, `clock_offset_s` adianta o relógio dos dois
      fluxos do overlay (`_scaled_overlay_graph`), então `t` continua sendo o do segmento inteiro.
    - Se o zoom é o mesmo em todos os keyframes o `scale` é estático; só o zoom animado paga o
      `eval=frame`. Posição em `x`/`y` sempre avalia por quadro no overlay.
    - Cada expressão vai entre aspas simples (o texto só tem números do `_number` e funções do
      FFmpeg), o que dispensa escapar cada vírgula e `;` e mantém o grafo curto.
    """

    # ponytail: o quadro inteiro é escalado, então zoom alto em fonte grande cria quadros enormes (zoom 4
    # em 4K para 9:16 passa de 13 mil pixels de largura) e `eval=frame` recria o scaler a cada quadro;
    # pré-recortar a fonte na região usada quando o zoom animado ou alto dominar o tempo de render.
    # ponytail: o overlay em yuv420p alinha a posição a pixel par da saída, erro de até 1 pixel; usar
    # overlay yuv444 se um acompanhamento sub-pixel for necessário.
    x_axis, x_animated = _reframe_axis(keyframes, "x")
    y_axis, y_animated = _reframe_axis(keyframes, "y")
    zoom_axis, zoom_animated = _reframe_axis(keyframes, "zoom")
    # Sem eixo animado (foco estático ou keyframes iguais) não há `s(t)` a calcular.
    positioned = (
        ";".join(_reframe_position_statements(keyframes)) + ";"
        if x_animated or y_animated or zoom_animated
        else ""
    )

    def expression(body: str, animated: bool) -> str:
        """Prefixa as instruções de `s(t)` só nas expressões cujo eixo varia."""

        return f"'{positioned if animated else ''}{body}'"

    width = _number(canvas_width)
    height = _number(canvas_height)
    scaled_width = expression(
        f"2*ceil(iw*{width}*({zoom_axis})/min(iw,ih*{width}/{height})/2-0.001)", zoom_animated
    )
    scale_options = f"w={scaled_width}:h=-2" + (":eval=frame" if zoom_animated else "")
    return _scaled_overlay_graph(
        input_label,
        scale_options=scale_options,
        overlay_x=expression(f"max(min(W/2-({x_axis})*w,0),W-w)", x_animated),
        overlay_y=expression(f"max(min(H/2-({y_axis})*h,0),H-h)", y_animated),
        segment_index=segment_index,
        segment_duration=segment_duration,
        frame_rate=frame_rate,
        canvas_width=canvas_width,
        canvas_height=canvas_height,
        clock_offset_s=clock_offset_s,
    )


def _video_segment_filter(
    segment: Mapping[str, Any],
    inputs: _GraphInputs,
    segment_index: int,
    canvas_width: int,
    canvas_height: int,
    frame_rate: float | None,
    reframe: Mapping[str, Any] | None = None,
    skip_s: float = 0.0,
    review_source_origin: Fraction | None = None,
    color: _SourceColor | None = None,
    look: tuple[str, float] | None = None,
    grid: bool = False,
) -> str:
    """Corta um vídeo e normaliza sua imagem para o canvas do perfil (qualquer proporção).

    `grid` diz que o ramo segue para a grade de quadros do plano (`_frame_grid_chain`) fora da revisão: como na
    revisão, `reframe` e `motion` ganham então um quadro clonado no fim da base, que a grade corta se sobrar.

    `crop` amplia até cobrir o canvas e recorta o centro (sem barras); `preserve` e `contain`
    cabem inteiros e preenchem o resto com preto. O canvas já chega na proporção do perfil,
    então este filtro não depende de ela ser 16:9.
    Com `reframe` (já normalizado pela validação, só existe com `crop`) o recorte central é
    trocado pelo recorte animado por keyframes sobre a fonte original (`_reframe_filter_graph`).
    O `trim` usa os tempos do plano menos o início da janela de decode da entrada.
    `skip_s` é o avanço do render ao vivo dentro do segmento (`TimeWindow.skip`): o recorte começa em
    `in_s + skip_s` e o segmento termina onde sempre terminou. Em `motion` e `reframe`, cujas
    expressões dependem do tempo do segmento, o fluxo base já chega com o relógio adiantado por
    `skip_s` (`_clock_shift`), de modo que `t` é exatamente o da full. Com 0 o filtro é o de sempre.
    Todo ramo entrega pixel quadrado (SAR 1:1) ao `concat`: `reframe` e `motion` por nascerem do
    `overlay` sobre `color`, e `crop`, `contain` e `preserve` pelo `setsar=1` que fecha o ramo.

    `[i:v:0]` é o vídeo real da entrada (invariante em `media._validate_probe_payload`: a miniatura
    anexada nunca é o primeiro stream de vídeo e as trilhas de dados não contam como vídeo). O
    `scale`, o `pad` e o recorte rodam na profundidade da fonte, e o `format=yuv420p` que fecha todo
    ramo converte uma fonte HEVC de 10 bits para os 8 bits da saída (numa fonte de 8 bits ele não
    muda nada), então o grafo é o mesmo para qualquer fonte e não depende do codec.

    Cor (phase 21): com `color` (cor ativa no plano), logo depois do `setsar=1` do início entram, nesta ordem, a faixa
    cheia ou a LUT de conversão da fonte, o `look` do segmento e a volta a YUV de faixa de TV (`_segment_color_filters`),
    antes do `tpad` da revisão, do dimensionamento e dos ramos `reframe` e `motion`; o resto do ramo trabalha sobre a
    imagem já colorida e sem `color` nem `look` o texto do filtro é o de sempre. `format=yuv420p` sozinho não converte
    a faixa de uma fonte cheia, por isso a conversão é explícita.
    Fonte HDR (HLG, PQ, BT.2020) usada sem `input_lut` passa pelo tone mapping (`_tonemap_filters`) no começo do ramo,
    com `profile.hdr_tonemap` ligado (padrão); desligado, sai convertida direto e lavada, como até a 2.16.
    """

    video = segment["video"]
    in_s = float(video["in_s"]) + skip_s
    input_index, offset = inputs.locate(str(video["source_id"]), in_s)
    start = _number(in_s - offset)
    end = _number(float(video["out_s"]) - offset)
    fit = str(video["fit"])
    # Só o que lê o tempo do segmento (`motion`, `reframe`) precisa do relógio adiantado; os demais
    # ramos não dependem dele e seguem com o fluxo zerado em T.
    time_driven = reframe is not None or "motion" in video
    clock_offset_s = skip_s if time_driven else 0.0
    if clock_offset_s and review_source_origin is not None:
        clock_offset_s += float(video["in_s"]) - review_source_origin
    if review_source_origin is not None:
        # O PTS da entrada e relativo ao seek; recupera a fase do primeiro quadro do segmento.
        rebase = f"setpts=PTS+{_clock_shift(offset - review_source_origin)}"
    else:
        rebase = f"setpts=PTS-STARTPTS+{_clock_shift(clock_offset_s)}" if clock_offset_s > 0 else "setpts=PTS-STARTPTS"
    filters = [
        f"trim=start={start}:end={end}",
        rebase,
        "setsar=1",
    ]
    chain_start = f"[{input_index}:v:0]"
    chain_prefix = ""
    head, mix, tail = _segment_color_filters(color, look)
    filters.extend(head)
    if mix is not None:
        # Look de intensidade intermediária: a cópia sem look (a) e a cópia com look (c) voltam a um só quadro por `mix`.
        look_path, original_weight, look_weight = mix
        label = f"v{segment_index}look"
        chain_prefix = (
            f"{chain_start}{','.join(filters)},split[{label}a][{label}b];"
            f"[{label}b]{_lut3d(look_path)}[{label}c];"
            f"[{label}a][{label}c]mix=inputs=2:weights='{original_weight} {look_weight}'[{label}m];"
        )
        chain_start = f"[{label}m]"
        filters = []
    filters.extend(tail)
    if (review_source_origin is not None or grid) and time_driven:
        # O `overlay` com `shortest=1` de `reframe` e `motion` (`_scaled_overlay_graph`) entrega um quadro a menos num
        # segmento curto, e sem reposição a janela da revisão saía com 149 de 150 quadros (erro C, phase 19). Um quadro
        # clonado no fim da base (`tpad`, o mesmo da grade) repõe a vaga e o `trim` da grade corta o que sobra. Desde a
        # 2.25.0 a full e a preview também seguem a grade (`grid`), então todas passam por aqui; sem taxa de quadros
        # conhecida não há grade e o ramo é o de antes.
        filters.append("tpad=stop_mode=clone:stop=1")
    if reframe is not None:
        base_label = f"v{segment_index}base"
        reframe_graph, reframe_label = _reframe_filter_graph(
            base_label,
            reframe["keyframes"],
            segment_index=segment_index,
            segment_duration=float(video["out_s"]) - float(video["in_s"]),
            frame_rate=frame_rate,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            clock_offset_s=clock_offset_s,
        )
        return (
            f"{chain_prefix}{chain_start}{','.join(filters)}[{base_label}];"
            f"{reframe_graph};[{reframe_label}]format=yuv420p[v{segment_index}]"
        )
    if fit == "crop":
        filters.extend(
            [
                f"scale={canvas_width}:{canvas_height}:force_original_aspect_ratio=increase",
                f"crop={canvas_width}:{canvas_height}:(iw-ow)/2:(ih-oh)/2",
            ]
        )
    else:
        filters.extend(
            [
                f"scale={canvas_width}:{canvas_height}:force_original_aspect_ratio=decrease",
                f"pad={canvas_width}:{canvas_height}:(ow-iw)/2:(oh-ih)/2:color=black",
            ]
        )
    # Pixel quadrado no FIM do ramo: o `scale` com razão inexata (1080p para 1080x1920, 1000x562 para
    # 992x558...) regrava o SAR para preservar a proporção, e o `setsar=1` do início do filtro já ficou
    # para trás. O `concat` recusa segmentos de SAR diferentes (o ramo `reframe` e o `motion` saem do
    # `overlay` sobre `color`, SAR 1:1) e o MP4 sairia declarando SAR como 10240:10239. Só altera o
    # metadado: o conteúdo dos quadros é o mesmo e, onde o SAR já era 1:1, o filtro não muda nada.
    filters.append("setsar=1")
    if "motion" in video:
        base_label = f"v{segment_index}base"
        motion_graph, motion_label = _motion_filter_graph(
            base_label,
            video["motion"],
            segment_index=segment_index,
            segment_duration=float(video["out_s"]) - float(video["in_s"]),
            frame_rate=frame_rate,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            clock_offset_s=clock_offset_s,
        )
        return (
            f"{chain_prefix}{chain_start}{','.join(filters)}[{base_label}];"
            f"{motion_graph};[{motion_label}]format=yuv420p[v{segment_index}]"
        )
    filters.append("format=yuv420p")
    return f"{chain_prefix}{chain_start}{','.join(filters)}[v{segment_index}]"


def timeline_frame_rate(document: Mapping[str, Any], validation: Mapping[str, Any]) -> Fraction | None:
    """Razão exata da taxa de quadros da timeline: a da fonte do primeiro segmento, a do `-r` da preview e da full.

    Fonte única da grade de quadros do plano, lida pelo grafo e por `render.live.review_frame_rate` (que acrescenta a
    recusa da taxa inválida e o padrão de 25 fps da revisão). `None` quando a fonte não informa taxa ou ela é inválida:
    o grafo então fica sem grade, como antes da 2.25.0.
    """

    first = str(document["segments"][0]["video"]["source_id"])
    rate, invalid = validation.get("_video_frame_rates", {}).get(first, (None, False))
    return None if invalid or rate is None else Fraction(rate)


def _window_first_slot(
    timeline_segments: Sequence[Mapping[str, Any]], window: TimeWindow, rate: Fraction
) -> int | None:
    """Vaga da grade em que começa a janela: a do primeiro segmento que a cruza, com o mesmo avanço do ramo dele.

    É a mesma conta do ramo de vídeo em `build_ffmpeg_graph` (`ceil(início × taxa)` mais `round(skip × taxa)`), para
    que o relógio global da janela e o primeiro quadro concatenado concordem. `None` se nenhum segmento cruza a janela.
    """

    for timeline_segment in timeline_segments:
        skip = window.skip(float(timeline_segment["start_s"]), float(timeline_segment["end_s"]))
        if skip is not None:
            first = math.ceil(Fraction(str(timeline_segment["start_s"])) * rate)
            return first + (round(Fraction(str(skip)) * rate) if skip else 0)
    return None


def _frame_grid_chain(segment_index: int, shift_s: float, rate: Fraction, first: int, last: int) -> str:
    """Põe o ramo `v{i}` nas vagas `[first, last)` da grade de `rate` e devolve `vgrid{i}`, com relógio zerado.

    Fonte única da grade da revisão e da full: o primeiro quadro do ramo vai para `shift_s`, o `fps` o leva à grade
    (descartando ou repetindo quadros de fonte em outra taxa), um único quadro clonado fecha a borda fracionária do fim
    sem preencher indefinidamente uma fonte truncada, e o `trim` por índice deixa exatamente `last - first` quadros.
    """

    return (f"[v{segment_index}]setpts=PTS+{_precise_number(shift_s)}/TB,"
            f"fps=fps={rate.numerator}/{rate.denominator}:eof_action=pass,tpad=stop_mode=clone:stop=1,"
            f"trim=start_pts={first}:end_pts={last},setpts=PTS-STARTPTS[vgrid{segment_index}]")


def _audio_track_filter(
    track: Mapping[str, Any],
    inputs: _GraphInputs,
    segment_index: int,
    track_index: int,
    required_duration: float,
    skip_s: float = 0.0,
    *,
    label: str | None = None,
    shaping: Sequence[str] = (),
) -> str | None:
    """Corta, repete quando solicitado, aplica ganho e cobre a janela global do grupo.

    Serve à faixa de segmento e à trilha de `audio_tracks` (phase 17): ambas têm `source_id`, `in_s`, `out_s`,
    `gain_db` e `loop`. A trilha passa `label` (o rótulo do segmento é `a{segmento}t{faixa}`) e `shaping`, os
    filtros de fade e de pontos de ganho (`_track_shaping_filters`), inseridos logo depois do `volume` estático;
    sem os dois o filtro é o de sempre, byte a byte.

    O `atrim` usa os tempos do plano menos o seek da janela de decode da entrada. O
    `asetpts=PTS-STARTPTS` zera o primeiro quadro entregue, então só preserva o alinhamento
    porque a janela recua o pre-roll de áudio (`render/windows.py`) e o áudio do recorte
    sempre chega inteiro; se ele faltasse, a trilha sairia adiantada em vez de acusar a lacuna.
    `[i:a:0]` é o único áudio da fonte (invariante de `media._validate_probe_payload`: no máximo um
    stream de áudio, e trilhas de dados e miniatura anexada não contam como áudio).

    `skip_s` é o avanço do render ao vivo dentro da janela de áudio do grupo (`TimeWindow.skip`): a
    trilha sem `loop` começa em `in_s + skip_s` e dura o que sobra da janela; a com `loop` repete o
    recorte inteiro e só depois descarta o começo (`atrim=start`), pois a repetição não tem `in_s`
    para avançar. Devolve `None` quando a trilha já acabou antes de T (`windows.track_in_s`). Com 0
    o filtro é o de sempre.
    """

    in_s = track_in_s(track, skip_s)
    if in_s is None:
        return None
    input_index, offset = inputs.locate(str(track["source_id"]), in_s)
    start = _number(in_s - offset)
    end = _number(float(track["out_s"]) - offset)
    gain = _number(track["gain_db"])
    filters = [
        f"atrim=start={start}:end={end}",
        "asetpts=PTS-STARTPTS",
    ]
    if bool(track.get("loop", False)):
        filters.extend(
            [
                "aloop=loop=-1:size=2147483647",
                f"atrim=duration={_number(required_duration)}",
                "asetpts=PTS-STARTPTS",
            ]
        )
        if skip_s > 0:
            filters.extend([f"atrim=start={_number(skip_s)}", "asetpts=PTS-STARTPTS"])
    else:
        filters.append(f"atrim=duration={_number(required_duration - skip_s)}")
    filters.extend(
        [
            f"volume={gain}dB",
            *shaping,
            "aresample=48000:async=0",
            "aformat=sample_rates=48000:channel_layouts=stereo",
        ]
    )
    label = label or f"a{segment_index}t{track_index}"
    return f"[{input_index}:a:0]{','.join(filters)}[{label}]"


MIN_GAIN_POINT_SPAN_S = 1e-9
"""Menor intervalo entre dois pontos de ganho no grafo: dois pontos mais próximos que isso (a validação só exige
`t_s` estritamente crescente) viram um degrau, em vez de uma divisão por zero na expressão."""


def _gain_points_db_expression(points: Sequence[Mapping[str, Any]]) -> str:
    """Expressão do ganho em dB, linear por trechos entre os pontos, em função do relógio `t` da trilha.

    O primeiro ponto vale antes dele, o último depois do último, e entre dois pontos consecutivos o ganho é a rampa
    `g_i + (g_{i+1} - g_i) * clip((t - t_i) / (t_{i+1} - t_i), 0, 1)`. Escolher o trecho é uma busca binária: o `aeval`
    avalia a expressão por amostra e por canal, e `if(lt(t, t_meio), esquerda, direita)` só avalia o ramo escolhido, então
    cada amostra paga `log2(pontos)` comparações e UMA rampa. A soma de uma rampa por par de pontos que veio antes custava
    O(pontos) por amostra (64 pontos: 18,3 s de CPU para 60 s de estéreo, medido na review da phase 17). O `clip` das
    folhas mantém o valor do primeiro ponto antes dele e o do último depois. Com um ponto só a expressão é o ganho dele.
    As vírgulas saem escapadas com barra invertida para o parser do grafo. Tempos e deltas passam por `_precise_number` (12
    casas), porque `_number` (6 casas) arredondaria um intervalo curto a zero e dividiria por zero; o intervalo tem piso em
    `MIN_GAIN_POINT_SPAN_S`.
    """

    comma = "\\,"

    def ramp(index: int) -> str:
        """Trecho entre o ponto `index` e o seguinte: o ganho do primeiro mais a rampa até o segundo, presa em 0 e 1."""

        before, after = points[index], points[index + 1]
        span = max(float(after["t_s"]) - float(before["t_s"]), MIN_GAIN_POINT_SPAN_S)
        delta = float(after["gain_db"]) - float(before["gain_db"])
        return (
            f"({_precise_number(float(before['gain_db']))}+({_precise_number(delta)})"
            f"*clip((t-{_precise_number(float(before['t_s']))})/{_precise_number(span)}{comma}0{comma}1))"
        )

    def tree(low: int, high: int) -> str:
        """Árvore de busca sobre os trechos `low` a `high` (índices de ponto): uma folha por trecho."""

        if high - low == 1:
            return ramp(low)
        middle = (low + high) // 2
        return f"if(lt(t{comma}{_precise_number(float(points[middle]['t_s']))}){comma}{tree(low, middle)}{comma}{tree(middle, high)})"

    if len(points) == 1:
        return _precise_number(float(points[0]["gain_db"]))
    return tree(0, len(points) - 1)


def _ducking_points(
    speech: Sequence[Sequence[float]], reduction_db: float, attack_s: float, release_s: float
) -> list[tuple[float, float]]:
    """Curva do ducking em dB, em tempo de timeline, a partir dos trechos de fala `(início, fim)` unidos e ordenados.

    É um seguidor com taxas fixas, linear em dB: durante a fala o ganho desce em direção a `reduction_db` na taxa
    `|reduction_db| / attack_s` e fora dela sobe de volta a 0 dB na taxa `|reduction_db| / release_s`. Fala isolada dá o
    trapézio `(início, 0)`, `(início + attack_s, reduction_db)`, `(fim, reduction_db)`, `(fim + release_s, 0)`; fala curta
    demais para chegar ao fundo e pausa curta demais para voltar a 0 dB cortam a rampa onde estão (a descida seguinte parte do
    nível em que a subida parou), então a curva é contínua, sem degrau. No máximo quatro pontos por fala, em `t` não
    decrescente, e a expressão do `aeval` sai da mesma árvore de busca dos `gain_points` (`_gain_points_db_expression`), com
    custo logarítmico por amostra (`tests/test_ducking_probe.py`: 2.000 falas em 26 min rodam 25x mais rápido que o tempo real).
    Sem fala ou com `reduction_db` igual a 0 não há curva.
    """

    if not speech or reduction_db >= 0:
        return []
    depth = -reduction_db
    fall_rate, rise_rate = depth / attack_s, depth / release_s
    points: list[tuple[float, float]] = []

    def add(time_s: float, level_db: float) -> None:
        """Acrescenta o ponto, sem repetir o que já é o último."""

        if points and abs(time_s - points[-1][0]) < 1e-9 and abs(level_db - points[-1][1]) < 1e-9:
            return
        points.append((time_s, level_db))

    level = 0.0
    clock = float(speech[0][0])
    for start, end in speech:
        start, end = float(start), float(end)
        if level < 0 and start > clock:
            reaches_zero = clock + (-level) / rise_rate
            if reaches_zero <= start:
                add(reaches_zero, 0.0)
                level = 0.0
            else:
                level += rise_rate * (start - clock)
        add(start, level)
        reaches_floor = start + max(level - reduction_db, 0.0) / fall_rate
        if reaches_floor <= end:
            add(reaches_floor, reduction_db)
            add(end, reduction_db)
            level = reduction_db
        else:
            level -= fall_rate * (end - start)
            add(end, level)
        clock = end
    add(clock + (-level) / rise_rate, 0.0)
    return points


def _track_ducking_points(
    points: Sequence[tuple[float, float]], track: Mapping[str, Any]
) -> list[dict[str, float]]:
    """Curva do ducking (tempo de timeline) em pontos `{t_s, gain_db}` do relógio da trilha, só com o que a trilha enxerga.

    O tempo da trilha é o da timeline menos o `start_s` dela. Ficam o último ponto em ou antes do início e o primeiro em ou
    depois do fim, mais o que há entre eles: fora deles a expressão é constante, então o corte não muda o ganho dentro da
    trilha e mantém a expressão pequena em episódios longos. Devolve vazio quando a curva vale 0 dB na trilha inteira.
    """

    start, duration = float(track["start_s"]), float(track["end_s"]) - float(track["start_s"])
    local = [(time_s - start, level_db) for time_s, level_db in points]
    first = max((index for index, (time_s, _) in enumerate(local) if time_s <= 0), default=0)
    last = min((index for index, (time_s, _) in enumerate(local) if time_s >= duration), default=len(local) - 1)
    kept = local[first:last + 1]
    if all(abs(level_db) < 1e-9 for _, level_db in kept):
        return []
    return [{"t_s": time_s, "gain_db": level_db} for time_s, level_db in kept]


def _track_shaping_filters(
    track: Mapping[str, Any], skip_s: float = 0.0, ducking_points: Sequence[Mapping[str, Any]] = ()
) -> list[str]:
    """Filtros de pontos de ganho e fades de uma trilha de `audio_tracks`, na ordem em que entram depois do `volume`.

    Os pontos de ganho usam `aeval`, avaliado por AMOSTRA, e os fades `afade` linear, também por amostra, ambos pelo
    relógio (PTS) da trilha. Escolha verificada em `tests/test_audio_tracks_probe.py`: o `volume` com `eval=frame`
    avalia a expressão uma vez por quadro, e como o `atrim` de um render desde T deixa um primeiro quadro parcial, as
    fronteiras de quadro mudam e o degrau de ganho entre dois pontos cai em amostras diferentes (até 2,19e-4, cerca
    de -73 dBFS), então o PCM desde T deixaria de ser idêntico ao da full. Trilha sem pontos mantém o `volume` estático
    de `_audio_track_filter`, que não depende do relógio.

    O `aeval` entrega amostras em dupla precisão (`dblp`), e o `amix` com uma entrada dupla e outra `fltp` soma em
    precisão diferente conforme a partição dos quadros, o que trocava o último bit de milhares de amostras entre a full e
    a revisão desde T (medido na phase 17: diferença de 1,5e-8, cerca de -156 dBFS, em duas trilhas, uma com pontos).
    O `aformat=sample_fmts=fltp` logo depois do `aeval` devolve a trilha ao formato das demais e o PCM volta a ser idêntico.

    Desde T (`skip_s` > 0, render ao vivo da revisão, passo 4 da phase) o relógio da trilha é adiantado em `skip_s`
    antes dos filtros e zerado depois (`asetpts=PTS+round(skip/TB)`, a mesma ideia do `_clock_shift` do vídeo), para
    `t` e o `st` do fade valerem os tempos da trilha inteira. Sem pontos nem fades devolve lista vazia, e o grafo da
    trilha fica só com ganho estático.

    `ducking_points` (phase 19) é a curva do ducking da música em dB, em tempo da trilha (`_track_ducking_points`), e só
    vem preenchida para `role: music`. Ela soma em dB à dos `gain_points` NO MESMO `aeval` (`(pontos)+(ducking)`): um
    filtro por amostra a menos e a mesma garantia de PCM idêntico desde T, provada em `tests/test_ducking_probe.py`. Sem
    ela o filtro é o de antes, byte a byte.
    """

    duration = float(track["end_s"]) - float(track["start_s"])
    points = list(track.get("gain_points") or [])
    fade_in = float(track.get("fade_in_s", 0))
    fade_out = float(track.get("fade_out_s", 0))
    shaping: list[str] = []
    expressions = [_gain_points_db_expression(points)] if points else []
    if ducking_points:
        expressions.append(_gain_points_db_expression(list(ducking_points)))
    if expressions:
        total = expressions[0] if len(expressions) == 1 else "+".join(f"({expression})" for expression in expressions)
        shaping.append(f"aeval=val(ch)*pow(10\\,({total})/20):c=same")
        shaping.append("aformat=sample_fmts=fltp")
    if fade_in > 0:
        shaping.append(f"afade=t=in:st=0:d={_number(fade_in)}")
    if fade_out > 0:
        shaping.append(f"afade=t=out:st={_number(duration - fade_out)}:d={_number(fade_out)}")
    if shaping and skip_s > 0:
        shaping = [f"asetpts=PTS+{_clock_shift(skip_s)}", *shaping, "asetpts=PTS-STARTPTS"]
    return shaping


def _crossfade_filters(required_duration: float, fade_in_s: float, fade_out_s: float, skip_s: float = 0.0) -> list[str]:
    """Filtros do crossfade equal-power de um grupo (phase 18): fade-in nos primeiros `fade_in_s` e fade-out nos últimos
    `fade_out_s` da janela de áudio do grupo, ambos `afade ... curve=qsin`. Sem fades devolve lista vazia.

    Por que `qsin` e por que não `acrossfade`: a curva `qsin` (quarto de seno) é equal-power, e o fade-out do lado que sai e
    o fade-in do lado que entra somam em potência constante (`sin² + cos² = 1`) para sinais não correlacionados, o que
    mantém o nível na sobreposição; a curva linear de `tri` dá um vale de 3 dB no meio. O `acrossfade` consome as duas
    entradas num filtro só e tiraria o grupo de cada segmento do `amix` global, onde normalização e limiter já valem
    (`tests/test_audio_tracks_render.py` proíbe a presença dele); com `afade` em cada grupo o `amix` soma como sempre.

    O `afade` é por amostra e pelo relógio (PTS) do grupo, como o das trilhas (`_track_shaping_filters`): desde T
    (`skip_s` > 0) o relógio é adiantado em `skip_s` antes e zerado depois (`asetpts=PTS+round(skip/TB)`), para o `st` do
    fade-out valer a duração da janela inteira. `tests/test_crossfade_probe.py` prova que o PCM desde T, no meio da
    sobreposição, é idêntico ao da full. A duração de cada fade é a `duration_s` do corte, que a validação limita abaixo
    da duração dos dois segmentos vizinhos, então o fade cabe na janela.
    """

    fades: list[str] = []
    if fade_in_s > 0:
        fades.append(f"afade=t=in:st=0:d={_number(fade_in_s)}:curve=qsin")
    if fade_out_s > 0:
        fades.append(f"afade=t=out:st={_number(required_duration - fade_out_s)}:d={_number(fade_out_s)}:curve=qsin")
    if fades and skip_s > 0:
        fades = [f"asetpts=PTS+{_clock_shift(skip_s)}", *fades, "asetpts=PTS-STARTPTS"]
    return fades


USER_AUDIO_TAIL = "aresample=48000:async=0,aformat=sample_rates=48000:channel_layouts=stereo"
"""Invariante que fecha todo filtro de áudio livre do plano (PLAN-03): o PCM volta a 48 kHz estéreo, o formato que os
ramos de áudio entregam ao `amix`, qualquer que seja a taxa ou o layout que a cadeia do usuário produziu."""


def _user_video_chain(input_label: str, output_label: str, chain: str, canvas_width: int, canvas_height: int) -> str:
    """Filtro de vídeo livre do plano (PLAN-03) sobre `input_label`, fechado pelas invariantes do canvas em `output_label`.

    A cadeia já passou por `plan/filters.validate_filter_chain` (linear, sem filtro de arquivo nem de tempo). Depois dela
    o quadro volta ao canvas cobrindo-o pelo centro (um `crop` do usuário vira aproximação, nunca barra nem distorção),
    ao pixel quadrado e ao `yuv420p` que o `concat` e as camadas esperam; num filtro que não muda o tamanho o `scale` não
    altera o quadro. É o mesmo texto na full, na preview e na revisão, porque é o mesmo grafo.
    ponytail: valores em pixel da cadeia valem no canvas de cada render (não são escalados na preview nem nas frações,
    ao contrário do RENDER-04), e expressões de tempo ou de número de quadro (`t`, `n`, `fade` por quadro) recomeçam no
    instante T da revisão ao vivo; a full é a referência. Escalar ou rebasear quando um plano real depender disso.
    """

    return (
        f"[{input_label}]{chain},scale={canvas_width}:{canvas_height}:force_original_aspect_ratio=increase,"
        f"crop={canvas_width}:{canvas_height}:(iw-ow)/2:(ih-oh)/2,setsar=1,format=yuv420p[{output_label}]"
    )


def _audio_segment_filter(
    segment: Mapping[str, Any],
    inputs: _GraphInputs,
    segment_index: int,
    required_duration: float,
    skip_s: float = 0.0,
    crossfade_in_s: float = 0.0,
    crossfade_out_s: float = 0.0,
) -> str | None:
    """Monta o grupo de áudio sem incluir implicitamente o áudio do vídeo exibido.

    `skip_s` é o avanço do render ao vivo dentro da janela de áudio do grupo. O grupo cujas trilhas
    já acabaram antes de T devolve `None` e sai do mix (nada dele é audível depois de T).

    `crossfade_in_s` e `crossfade_out_s` (phase 18) vêm da timeline (`crossfade_in_s`/`crossfade_out_s` do segmento, só
    nos cortes J ou L com `crossfade: true`) e aplicam `_crossfade_filters` à SAÍDA do grupo, depois das faixas somadas e
    antes do posicionamento e do `amix` global; assim normalização e limiter valem sem regra nova. Em J o seguinte
    já começa `d` antes (janela estendida) e em L o anterior termina `d` depois, então o fade-in cobre os primeiros `d` da
    janela do seguinte e o fade-out os últimos `d` da janela do anterior, e a sobreposição tem exatamente `d`. Com os dois
    em 0 o grupo é o da 2.9.0, byte a byte. Grupo `mute` não passa por aqui e o sem faixas (silêncio) não leva fade.
    """

    audio = segment["audio"]
    tracks = list(audio["tracks"])
    output_label = f"aseg{segment_index}"
    if not tracks:
        duration = _number(required_duration - skip_s)
        return (
            f"anullsrc=r=48000:cl=stereo,atrim=duration={duration},"
            f"asetpts=PTS-STARTPTS[{output_label}]"
        )

    track_labels: list[str] = []
    parts: list[str] = []
    for track_index, track in enumerate(tracks):
        part = _audio_track_filter(
            track,
            inputs,
            segment_index,
            track_index,
            required_duration,
            skip_s,
        )
        if part is None:
            continue
        parts.append(part)
        track_labels.append(f"a{segment_index}t{track_index}")
    if not track_labels:
        return None

    fades = _crossfade_filters(required_duration, crossfade_in_s, crossfade_out_s, skip_s)
    # Com fade o grupo somado ganha um rótulo intermediário e os fades fecham em `output_label`.
    mixed_label = f"{output_label}x" if fades else output_label
    # Filtro de áudio livre do grupo (PLAN-03): depois das faixas somadas e antes dos fades do crossfade, fechado por
    # `USER_AUDIO_TAIL`; sem ele o grupo é o de antes, byte a byte.
    user_chain = audio.get("filter")
    summed_label = f"{output_label}u" if user_chain else mixed_label
    if len(track_labels) == 1:
        parts.append(f"[{track_labels[0]}]anull[{summed_label}]")
    else:
        inputs = "".join(f"[{label}]" for label in track_labels)
        parts.append(
            f"{inputs}amix=inputs={len(track_labels)}:duration=longest:"
            f"dropout_transition=0:normalize=0[{summed_label}]"
        )
    if user_chain:
        parts.append(f"[{summed_label}]{str(user_chain).strip()},{USER_AUDIO_TAIL}[{mixed_label}]")
    if fades:
        parts.append(f"[{mixed_label}]{','.join(fades)}[{output_label}]")
    return ";".join(parts)


def _position_audio_group(input_label: str, start_s: float, group_index: int | str) -> str:
    """Desloca um grupo (segmento ou trilha de `audio_tracks`) para a timeline global sem alterar seu ganho explícito.

    O `adelay` põe o silêncio na frente, e `SAMPLE_COUNT_TIMESTAMPS` refaz o timestamp pela contagem de amostras logo
    depois dele. Sem isso, no FFmpeg 9.0.1 o `adelay` pode emitir o silêncio antes de receber o primeiro quadro, com
    timestamp `NOPTS` seguido de valores sem sentido (depende da ordem em que o grafo pede os quadros, então um plano
    pequeno passava e um maior não); o `amix` e o `atrim` global se guiam pelo timestamp e jogavam fora o começo: o
    primeiro segmento audível ia para t=0 e as trilhas sob segmentos `mute` sumiam. O ramo chega aqui com timestamp a
    partir de 0 (`asetpts=PTS-STARTPTS` no corte), então a contagem a partir de 0 inclui o silêncio e as amostras são as
    mesmas de antes; só o timestamp passa a ser o certo. Grupo em 0 não leva `adelay` e segue com `anull`.
    """

    if start_s < 0:
        raise ValueError("janela de áudio negativa")
    output_label = f"apos{group_index}"
    if start_s <= 0:
        return f"[{input_label}]anull[{output_label}]"
    delay = _number(start_s * 1000)
    return f"[{input_label}]adelay={delay}|{delay},{SAMPLE_COUNT_TIMESTAMPS}[{output_label}]"


def _with_audio_tracks(document: Mapping[str, Any], validation: Mapping[str, Any]) -> Mapping[str, Any]:
    """Devolve o documento com `audio_tracks` trocado pela versão validada (padrões aplicados e `out_s` da fonte).

    O plano cru não traz os padrões (`in_s`, `gain_db`, fades) nem o fim da leitura da fonte (`out_s`, que com `loop` é a
    duração dela), então grafo e planejador de janelas leem a trilha validada, de `validate_plan`. Documento sem
    `audio_tracks` (ou com a lista vazia) volta intacto, e o grafo é o de antes. Quem tira as trilhas do documento (render
    do vídeo ao vivo) as tira de todo o grafo, porque só o documento diz se elas existem.
    """

    if not document.get("audio_tracks"):
        return document
    return {**document, "audio_tracks": list(validation["audio_tracks"])}


def _ducking_for_tracks(document: Mapping[str, Any], validation: Mapping[str, Any]) -> list[tuple[float, float]]:
    """Curva do ducking do plano em tempo de timeline, ou vazia quando não há o que reduzir.

    Vazia sem `audio_processing.ducking` (`false`: grafo da 2.11.0) e sem trilha `role: music` no documento. Com os dois
    presentes exige `validation["_ducking_speech"]` e levanta `ValueError` se faltar.
    """

    ducking = validation["audio_processing"].get("ducking")
    if not ducking or not any(track.get("role") == "music" for track in document.get("audio_tracks", ())):
        return []
    speech = validation.get("_ducking_speech")
    if speech is None:
        raise ValueError("fala do ducking não carregada na validação")
    return _ducking_points(speech, float(ducking["reduction_db"]), float(ducking["attack_s"]), float(ducking["release_s"]))


def _positioned_audio_tracks(
    document: Mapping[str, Any],
    inputs: _GraphInputs,
    window: TimeWindow,
    start_s: float,
    validation: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """Monta e posiciona cada trilha de `audio_tracks` na timeline global; devolve as partes e os rótulos para o `amix`.

    Cada trilha é um ramo próprio (corte, `loop`, ganho, pontos, fades, 48 kHz estéreo, ver `_audio_track_filter` e
    `_track_shaping_filters`) posto por `adelay` em `start_s` da trilha, depois de `start_s` da janela de tempo quando há
    uma (mesma regra de `_positioned_segment_audio`). Elas somam no `amix` global junto dos grupos dos segmentos, sob
    qualquer `mute`, porque não pertencem a segmento. Com janela, a trilha que já acabou antes de T sai do grafo e a que
    contém T começa em `in_s + avanço` (`TimeWindow.skip`).

    Com `audio_processing.ducking` (phase 19) cada trilha `role: music` leva a curva de ducking antes do `amix` global
    (`_ducking_points`), com a fala que a validação carregou (`validation["_ducking_speech"]`, de
    `plan.validation.attach_ducking_speech`); `voice` e `effect` nunca são reduzidas. Ducking ligado e fala não carregada
    é erro de quem chama (`ValueError`), nunca um render sem ducking calado. Quem tira as trilhas do documento (vídeo ao
    vivo) não chega aqui e não precisa da fala.
    """

    parts: list[str] = []
    labels: list[str] = []
    ducking = _ducking_for_tracks(document, validation)
    for index, track in enumerate(document.get("audio_tracks", ())):
        track_start = float(track["start_s"])
        skip = window.skip(track_start, float(track["end_s"]))
        if skip is None:
            continue
        part = _audio_track_filter(
            track, inputs, 0, index, float(track["end_s"]) - track_start, skip,
            label=f"atrack{index}",
            shaping=_track_shaping_filters(
                track, skip, _track_ducking_points(ducking, track) if ducking and track.get("role") == "music" else ()
            ),
        )
        if part is None:
            continue
        position = max(0.0, track_start - start_s) if start_s else track_start
        parts.extend([part, _position_audio_group(f"atrack{index}", position, f"t{index}")])
        labels.append(f"apost{index}")
    return parts, labels


def _global_audio_filter(
    group_labels: list[str],
    timeline_duration: float,
    user_chain: str | None = None,
) -> tuple[list[str], str]:
    """Mixa os grupos posicionados (segmentos e trilhas de `audio_tracks`) e recorta o resultado à timeline visual.

    É o ponto único em que as trilhas somam com o áudio dos segmentos (`amix` com `normalize=0`), antes de
    `_audio_processing_filters`: o ganho estático de normalização e o limiter valem para o mix inteiro.
    `user_chain` é o `audio_processing.filter` do plano (PLAN-03): entra no mix, antes do recorte, fechado por
    `USER_AUDIO_TAIL`, então a malha de sonoridade mede o resultado já filtrado. Sem ele o texto é o de antes.
    ponytail: filtro com estado (compressor, `loudnorm`) parte frio em T na revisão, como o limiter; a full é a referência.
    """

    if not group_labels:
        raise ValueError("nenhum grupo de áudio para mixar")

    parts: list[str] = []
    if len(group_labels) == 1:
        mixed_label = group_labels[0]
    else:
        mixed_label = "aglobalmix"
        inputs = "".join(f"[{label}]" for label in group_labels)
        parts.append(
            f"{inputs}amix=inputs={len(group_labels)}:duration=longest:"
            f"dropout_transition=0:normalize=0[{mixed_label}]"
        )
    output_label = "aglobal"
    user = f"{user_chain.strip()},{USER_AUDIO_TAIL}," if user_chain else ""
    parts.append(
        f"[{mixed_label}]{user}atrim=start=0:end={_number(timeline_duration)},"
        f"asetpts=PTS-STARTPTS[{output_label}]"
    )
    return parts, output_label


def _audio_processing_filters(
    audio_label: str,
    processing: Mapping[str, Any],
    gain_db: float | None = None,
) -> tuple[list[str], str]:
    """Aplica o ganho de normalização e o limiter na saída mixada, preservando o ganho explícito das faixas.

    Sem `normalize_loudness` e sem limiter devolve o rótulo recebido e nenhum filtro (o grafo é o de antes).
    Com qualquer um dos dois a cadeia termina em `SAMPLE_COUNT_TIMESTAMPS`, que refaz o timestamp pela contagem de
    amostras: o PCM é contínuo, então só o rótulo de tempo precisa ser corrigido (sem isso o limiter sozinho produzia
    passos de 1.023 e 1.025 amostras, e `ui.review.scan_audio_fragments` recusa o `tfdt` que recua). É o mesmo grafo da
    full, da preview, da revisão e do áudio contínuo persistido, e o texto dele entra na chave desse áudio
    (`live.review_audio_key`).

    Normalização (decisão 2 da phase 15): com `normalize_loudness` o alvo `target_lufs` não vira filtro; vira o ganho
    ESTÁTICO `gain_db`, um `volume` único para a timeline inteira, antes do limiter. Quem o calcula é a malha fechada de
    `render/loudness.py` (mede a sonoridade integrada do próprio resultado e corrige), e o recebe de um cálculo ou do
    cache. O `loudnorm` dinâmico saiu porque media o mix por janela e entregava 2,2 a 4,4 LU abaixo do alvo no
    episódio de referência. `gain_db=None` aplica 0 dB (nenhum filtro `volume`): é o grafo que só mede o próprio mix
    (primeira medição da malha) e o de quem ainda não tem o ganho; o valor passa por `validated_audio_gain_db`.
    Plano sem normalização ignora `gain_db`.

    O limiter (`teto = limiter.ceiling_dbfs`) é este encadeamento, nesta ordem:
    1. `aresample=192000` (`LIMITER_OVERSAMPLE_RATE_HZ`): o `alimiter` só vê picos de amostra, e o pico real
       (entre amostras) do PCM de 48 kHz só vira pico de amostra a 4x;
    2. `alimiter` em `teto - LIMITER_MARGIN_DB` (margem para o AAC, ver a constante). O filtro não representa limite
       abaixo de `MIN_LIMITER_DBFS`; quando `teto - margem` fica abaixo dele (teto abaixo de cerca de -20 dBFS) ele
       trabalha no piso e o ganho que falta entra como `volume` DEPOIS dele. Antes do limiter o ganho não vale: o
       pico fica no piso, acima de um teto mais baixo;
    3. `aresample=48000` e `SAMPLE_COUNT_TIMESTAMPS`.

    Sem limiter, o pico do AAC não tem proteção no grafo: a malha fechada limita o ganho para o pico real do MP4 ficar em
    `loudness.NO_LIMITER_PEAK_CEILING_DBFS` ou abaixo; com limiter ela confere o pico do AAC contra o teto dele.
    """

    filters: list[str] = []
    current = audio_label
    retimed = False
    if bool(processing.get("normalize_loudness", False)):
        retimed = True
        if gain_db is not None:
            next_label = "anormalized"
            filters.append(f"[{current}]volume={_number(validated_audio_gain_db(gain_db))}dB[{next_label}]")
            current = next_label

    limiter_value = processing.get("limiter", {})
    if isinstance(limiter_value, Mapping) and bool(limiter_value.get("enabled", False)):
        ceiling = float(limiter_value.get("ceiling_dbfs", -1))
        inner_ceiling = ceiling - LIMITER_MARGIN_DB
        limiter_dbfs = max(inner_ceiling, MIN_LIMITER_DBFS)
        post_gain = inner_ceiling - limiter_dbfs
        next_label = "alimited"
        limit = _number(10 ** (limiter_dbfs / 20))
        chain = [
            f"aresample={LIMITER_OVERSAMPLE_RATE_HZ}",
            f"alimiter=limit={limit}:level=0:latency=1",
        ]
        if post_gain < -0.000001:
            chain.append(f"volume={_number(post_gain)}dB")
        chain.extend([f"aresample={MIXED_AUDIO_RATE_HZ}", SAMPLE_COUNT_TIMESTAMPS])
        filters.append(f"[{current}]{','.join(chain)}[{next_label}]")
        current = next_label
    elif retimed:
        next_label = "aretimed"
        filters.append(f"[{current}]{SAMPLE_COUNT_TIMESTAMPS}[{next_label}]")
        current = next_label
    return filters, current


def _layer_span(start: object, size: object, extent: int) -> tuple[int, int]:
    """Converte posição e tamanho normalizados (0 a 1) da camada em pixels `(início, fim)` de um eixo.

    Mesma regra de arredondamento do canvas inteiro: início truncado e dentro do quadro, fim
    arredondado para cima e limitado ao quadro. Serve a qualquer largura de referência, o que
    permite calcular a caixa da full mesmo quando o grafo é o da preview.
    """

    first = min(extent - 1, int(float(start) * extent))
    last = min(extent, math.ceil((float(start) + float(size)) * extent))
    return first, last


def _scaled_font_size(size_px: int, canvas_width: int, reference_width: int) -> int:
    """Corpo da fonte no canvas renderizado: `size_px` vale na largura da full (decisão 11 da phase 5).

    Na full (`canvas_width == reference_width`) devolve `size_px` sem alteração; na preview devolve
    `size_px × canvas_width / reference_width` arredondado (meio para cima, em inteiros, sem erro
    de ponto flutuante) e com mínimo de 1.
    """

    # ponytail: corpo arredondado a pixel inteiro (mínimo 1) e dica de glifos em fonte pequena variam
    # a largura da preview em poucos por cento da full, usar `fontsize` fracionário se isso incomodar.
    return max(1, (2 * size_px * canvas_width + reference_width) // (2 * reference_width))


def _scaled_style_pixels(value: int, canvas_width: int, reference_width: int) -> int:
    """Escala um valor de estilo em pixels (`shadow`, `outline` e `padding_px` da `box`) da largura da full para o canvas.

    Mesma regra do corpo da fonte (`_scaled_font_size`, decisão 18 da phase 5): na full devolve o
    valor declarado; na preview, o valor × razão das larguras arredondado, com magnitude mínima de 1
    para qualquer valor diferente de zero. O sinal é preservado (deslocamentos podem ser negativos)
    e o zero continua zero (deslocamento nulo num eixo).
    """

    if value == 0:
        return 0
    scaled = _scaled_font_size(abs(value), canvas_width, reference_width)
    return scaled if value > 0 else -scaled


def _text_effects_reach(style: Mapping[str, Any], scaled: Any) -> int:
    """Quanto contorno e sombra passam do bloco de texto, em pixels, para o texto recuar da borda da caixa.

    O contorno (`borderw`) avança a largura dele em todos os lados. A sombra é a cópia do texto com o contorno,
    deslocada e desfocada: alcança o contorno mais o maior deslocamento mais 3 sigmas do `gblur` (onde a cauda
    gaussiana já some). `scaled` converte os pixels da full para o canvas (`int` mede na própria full). Sem
    contorno nem sombra devolve 0, e `_text_layer_filter` fica igual ao de antes.
    """

    outline = scaled(int(style["outline"]["width_px"])) if "outline" in style else 0
    reach = outline
    if "shadow" in style:
        shadow = style["shadow"]
        offset = max(abs(scaled(int(shadow["offset_x_px"]))), abs(scaled(int(shadow["offset_y_px"]))))
        sigma = scaled(int(shadow["blur_px"])) * SHADOW_SIGMA_PER_BLUR_PX
        reach = outline + offset + math.ceil(3 * sigma)
    return reach


def _signed_offset(base: str, delta: int) -> str:
    """Soma um deslocamento inteiro a uma expressão de posição do `drawtext`, omitindo o zero."""

    return base if delta == 0 else f"{base}{delta:+d}"


def _drawtext_filter(
    font_file: str,
    font_size: int,
    color: str,
    text: str,
    align: str,
    x: str,
    y: str,
    outline: tuple[int, str] | None,
    box: tuple[str, int] | None = None,
) -> str:
    """Monta um `drawtext` do texto da camada, com contorno (`borderw`/`bordercolor`) e caixa (`box`) opcionais.

    Serve ao texto nítido, à cópia da sombra e à superfície da caixa, que diferem só na cor, na posição,
    no contorno e na caixa. Sem contorno nem caixa o resultado é o `drawtext` de antes do estilo, byte a
    byte. As cores só chegam aqui depois de casar `HEX_COLOR_PATTERN`, `outline` traz a largura já
    escalada, inteira e validada, e `box` traz `(cor, folga)` com a folga já escalada: o `drawtext` desenha
    UMA caixa por bloco, com a largura da linha mais longa, e `boxborderw` a estende pela folga nos quatro
    lados (provado em `tests/test_text_box_probe.py`).
    """

    border = f"borderw={outline[0]}:bordercolor={outline[1]}:" if outline else ""
    box_options = f":box=1:boxcolor={box[0]}:boxborderw={box[1]}" if box else ""
    return (
        f"drawtext=fontfile='{_escape_filter_value(font_file)}':fontsize={font_size}:"
        f"fontcolor={color}:{border}text='{_escape_filter_value(text)}':expansion=none:"
        f"text_align={align}:x={x}:y={y}{box_options}"
    )


def _text_layer_filter(
    input_label: str,
    layer: Mapping[str, Any],
    layer_index: int,
    canvas_width: int,
    canvas_height: int,
    font_file: str,
    reference_width: int,
    style: Mapping[str, Any] | None = None,
    *,
    anchor_bottom: bool = False,
    window_start_s: float = 0.0,
    surface_from_layer_start: bool = False,
) -> tuple[str, str]:
    """Desenha texto com o arquivo de fonte validado e o sobrepõe no intervalo declarado.

    A caixa e o `drawtext` usam o canvas renderizado, mas `size_px` é definido na largura da full
    (`reference_width`): o corpo da fonte é escalado por `_scaled_font_size` e a quebra de linha
    (`wrap`) é calculada com o `size_px` e a largura de caixa da full. Assim preview e full quebram
    nos mesmos pontos e o texto ocupa a mesma fração do quadro; com `reference_width` igual ao
    canvas (full) o filtro é idêntico ao anterior a esta escala.

    `style` é o `shadow`/`outline`/`box` já validado e normalizado da camada (`validation["_text_styles"]`).
    O contorno é o `borderw` do `drawtext`. A sombra é uma segunda superfície RGBA da caixa com a
    cópia do texto (e do contorno) na cor da sombra, deslocada, desfocada por `gblur` e com o alfa
    multiplicado pela opacidade, composta por `overlay` atrás do texto nítido. O rótulo de saída da
    superfície (`textlayerN`) é o mesmo com ou sem estilo, então o resto do grafo não muda; sem
    `style` o filtro é idêntico ao anterior ao estilo. Os valores em pixels do estilo são os da
    largura da full e a preview os escala como o `size_px` (`_scaled_style_pixels`).

    A caixa de fundo (`box`, phase 20) é a terceira superfície, a de baixo: um `drawtext` com `box=1` e
    `boxborderw` = folga, na cor da caixa e com o texto na mesma cor (invisível sobre ela), e o alfa da
    opacidade multiplicado uma vez no fim (`colorchannelmixer=aa`, omitido em opacidade 1). `boxcolor=cor@alfa`
    não serve: sobre superfície transparente o `drawtext` multiplica o alfa da caixa pelo do fundo e a
    composição sai errada (`tests/test_text_box_probe.py`). A ordem de composição é caixa, sombra, texto com
    contorno, então a sombra cai sobre a caixa. Com `box` o texto entra deslocado pela folga dentro da
    superfície (esquerda e topo em `x=folga`/`y=folga`; direita e base recuam a folga; o centro já é
    simétrico), para a caixa não ser recortada, e a quebra automática usa a largura da camada menos as duas
    folgas, medidas na largura da full como o `size_px`. A caixa acompanha o bloco de texto (largura da linha
    mais longa), não a camada inteira.

    `anchor_bottom` serve às legendas: o bloco inteiro termina na base da caixa, mesmo
    quando a quantidade de linhas muda. Camadas mantêm a posição original no topo.

    Superfície estática: o texto não muda no tempo, então texto nítido, sombra, desfoque e a composição
    dos dois são feitos sobre UM quadro, e o `loop` repete esse quadro pronto só no intervalo visível
    (a camada de imagem, `_media_layer_filter`, nem repete: o `overlay` guarda o quadro único com
    `eof_action=repeat`; o texto mantém o `loop` porque a cauda e o fim da superfície já estão provados
    nesta construção, inclusive nas legendas). O primeiro quadro repetido cai na grade de 25 fps
    no quadro que contém o início visível (`floor` na base de tempo 1/25), então um início fora da grade
    não perde o primeiro quadro visível (provado em `tests/test_text_style.py`). Antes, cada superfície
    nascia em t = 0 e o `overlay` precisava desenhá-la quadro a quadro até o início da camada antes do
    primeiro quadro da montagem: com dezenas de camadas espalhadas o primeiro byte do stream passava de
    minutos na montagem S04E36 antes da correção medida em 10/10/2026.

    O fim também é garantido: o texto cobre o último quadro de saída com tempo menor que `end_s`, em qualquer
    taxa de quadros (phase 10, E8; `TEXT_SURFACE_TAIL_S`). Antes a superfície terminava até um quadro de saída
    antes de `end_s` (S04E41, camada de 103,746 a 109,746 s: o quadro 3289, em 109,743 s, saía sem o texto), na
    full, na preview, na revisão e nas legendas, que usam esta mesma construção.

    `window_start_s` é o T de um render ao vivo (`TimeWindow`): o relógio do grafo é o da timeline e a
    camada que já abriu antes de T passa a ser repetida a partir de T. Com 0 o início visível é o da
    camada.

    `surface_from_layer_start` (revisão) mantém a superfície a partir do início da camada mesmo com T depois
    dele. O último quadro da superfície depende da fase do início na grade de 25 quadros (`hold`, abaixo), então
    uma superfície que começasse em T acabaria num quadro de saída diferente conforme o T da janela (S04E41,
    camada de 103,746 a 109,746 s, quadro 3289). Começando na camada, a superfície é a da full em qualquer janela
    e o texto acaba nos mesmos quadros dela; os quadros anteriores a T são descartados pelo `overlay`. O custo é
    repetir o quadro pronto desde o início da camada, sem desenhar nada de novo.

    Recuo dos efeitos (`_text_effects_reach`): a superfície tem o tamanho da caixa e nada é desenhado fora dela,
    então o texto recua das bordas da caixa pelo alcance do contorno e da sombra (somado à folga do `box`), e a
    quebra automática desconta esse recuo dos dois lados. Antes o texto encostava na borda e a superfície recortava
    o contorno e a sombra: a legenda, ancorada na base, perdia o contorno embaixo da última linha (Shorts do
    S04E26, 2026-11-28). Sem contorno nem sombra o recuo é 0 e o filtro é o de antes, byte a byte. O bloco de texto
    mais alto que a caixa continua recortado no topo: dimensionar a camada com folga.

    A caixa é uma só por bloco (largura da linha mais longa) por padrão; com `box.mode: "line"` (2.17.0) cada linha
    ganha a própria caixa (`drawtexts`, abaixo). A caixa também é recortada pela superfície quando o bloco mais as
    duas folgas excede a altura da camada: dimensionar a camada com folga.
    """

    left, right = _layer_span(layer["x"], layer["width"], canvas_width)
    top, bottom = _layer_span(layer["y"], layer["height"], canvas_height)
    box_width = max(1, right - left)
    box_height = max(1, bottom - top)
    reference_left, reference_right = _layer_span(layer["x"], layer["width"], reference_width)
    style = style or {}
    box_style = style.get("box")
    # Folga da caixa e recuo dos efeitos na largura da full: descontam os dois lados da largura de quebra (preview e
    # full quebram igual).
    reference_padding = int(box_style["padding_px"]) if box_style else 0
    reference_effects = _text_effects_reach(style, int)
    text = _layer_text(
        str(layer["text"]),
        wrap=bool(layer["wrap"]),
        size_px=int(layer["size_px"]),
        box_width=max(1, reference_right - reference_left - 2 * (reference_padding + reference_effects)),
        font_file=font_file,
    )
    font_size = _scaled_font_size(int(layer["size_px"]), canvas_width, reference_width)
    start = _number(layer["start_s"])
    end = _number(layer["end_s"])
    align = str(layer["align"])
    layer_label = f"textlayer{layer_index}"
    output_label = f"vtext{layer_index}"

    def scaled(value: int) -> int:
        """Valor de estilo em pixels da full convertido para o canvas renderizado."""

        return _scaled_style_pixels(value, canvas_width, reference_width)

    # Folga da caixa no canvas renderizado; sem `box` é 0 e as posições abaixo são as de sempre, byte a byte.
    padding = scaled(reference_padding)
    outline = None
    if "outline" in style:
        outline = (scaled(int(style["outline"]["width_px"])), str(style["outline"]["color"]))
    # O texto recua da borda da caixa pela folga e pelo alcance do contorno e da sombra, para os efeitos caberem na
    # superfície (do tamanho da caixa) em vez de serem recortados por ela.
    inset = padding + _text_effects_reach(style, scaled)
    align_x = {
        "left": str(inset),
        "center": "(w-text_w)/2",
        "right": _signed_offset("w-text_w", -inset),
    }[align]
    align_y = _signed_offset("h-text_h", -inset) if anchor_bottom else str(inset)
    lines = text.split("\n")
    # Caixa por linha (`box.mode: "line"`, 2.17.0): o `drawtext` só desenha UMA caixa por bloco, então cada linha vira o
    # próprio `drawtext` nas três superfícies (caixa, sombra e texto), na mesma conta de posição: o topo do bloco mais
    # `i` alturas de linha (`lh`, a do próprio `drawtext`), e a base, no `anchor_bottom`, `n` alturas acima da borda.
    # Assim cada caixa tem a largura da própria linha e o texto continua sobre ela. Uma linha só fica no bloco (grafo de
    # antes); linha vazia não desenha nada e só ocupa o lugar.
    per_line = bool(box_style) and box_style.get("mode") == BOX_MODE_LINE and len(lines) > 1
    line_top = _signed_offset(f"h-{len(lines)}*lh", -inset) if anchor_bottom else str(inset)

    def drawtexts(color: str, x: str, y_shift: int, line_outline: tuple[int, str] | None,
                  box: tuple[str, int] | None = None) -> str:
        """`drawtext` do bloco inteiro ou, no modo por linha, um por linha não vazia, deslocado `y_shift` na vertical."""

        if not per_line:
            return _drawtext_filter(
                font_file, font_size, color, text, align, x, _signed_offset(align_y, y_shift), line_outline, box
            )
        return ",".join(
            _drawtext_filter(font_file, font_size, color, line, align, x,
                             _signed_offset(f"{line_top}+{index}*lh", y_shift), line_outline, box)
            for index, line in enumerate(lines) if line
        )

    # Superfície do texto nítido: um único quadro `color` transparente do tamanho da caixa e o `drawtext`.
    single_frame = f"s={box_width}x{box_height}:r=25,trim=end_frame=1,format=rgba,"
    face = f"color=c=black@0:{single_frame}" + drawtexts(str(layer["color"]), align_x, 0, outline)
    # Repetição do quadro pronto no intervalo visível. A base de tempo da superfície é 1/25 (`r=25`),
    # então `floor(início/TB)` é o quadro da grade de 25 fps que contém o início (o primeiro quadro de saída
    # visível não depende da cauda). No fim, `TEXT_SURFACE_TAIL_S` leva o último quadro da superfície a `end` ou
    # depois dele, e o `enable` do overlay corta o texto no tempo exato de `end`.
    visible_start = float(layer["start_s"]) if surface_from_layer_start else max(float(layer["start_s"]), window_start_s)
    hold = (
        f",loop=loop=-1:size=1:start=0,"
        f"trim=duration={_precise_number(float(layer['end_s']) - visible_start + TEXT_SURFACE_TAIL_S)},"
        f"setpts=PTS-STARTPTS+floor({_precise_number(visible_start)}/TB)"
    )
    box_surface = None
    if box_style:
        box_color = str(box_style["color"])
        # Superfície da caixa: opaca na cor dela e com o texto na mesma cor (só o bloco `box` aparece); a opacidade
        # entra uma vez, no alfa, como na sombra.
        box_surface = f"color=c={box_color}@0:{single_frame}" + drawtexts(
            box_color, align_x, 0, None, (box_color, padding)
        )
        if float(box_style["opacity"]) != 1.0:
            box_surface += f",colorchannelmixer=aa={_number(box_style['opacity'])}"
        box_label = f"textbox{layer_index}"
        box_surface = f"{box_surface}[{box_label}];"
    if "shadow" in style:
        shadow = style["shadow"]
        shadow_color = str(shadow["color"])
        shadow_outline = (outline[0], shadow_color) if outline else None
        # A superfície nasce na cor da sombra (alfa 0) para o desfoque não escurecer a cor nas
        # bordas, e o texto é desenhado opaco: a opacidade entra uma única vez, no alfa, depois do
        # desfoque (com alfa no `drawtext` o miolo da letra e o contorno se somariam).
        shadow_surface = f"color=c={shadow_color}@0:{single_frame}" + drawtexts(
            shadow_color,
            _signed_offset(align_x, scaled(int(shadow["offset_x_px"]))),
            scaled(int(shadow["offset_y_px"])),
            shadow_outline,
        )
        # O desfoque, passo caro (~30 ms de CPU por quadro numa caixa de 2473x212), roda uma vez só.
        blur = scaled(int(shadow["blur_px"]))
        if blur > 0:
            shadow_surface += f",gblur=sigma={_number(blur * SHADOW_SIGMA_PER_BLUR_PX)}"
        shadow_surface += f",colorchannelmixer=aa={_number(shadow['opacity'])}"
        shadow_label = f"textshadow{layer_index}"
        face_label = f"textface{layer_index}"
        if box_surface:
            behind_label = f"textboxshadow{layer_index}"
            surface = (
                f"{box_surface}{shadow_surface}[{shadow_label}];{face}[{face_label}];"
                f"[{box_label}][{shadow_label}]overlay=format=auto[{behind_label}];"
                f"[{behind_label}][{face_label}]overlay=format=auto{hold}[{layer_label}]"
            )
        else:
            surface = (
                f"{shadow_surface}[{shadow_label}];{face}[{face_label}];"
                f"[{shadow_label}][{face_label}]overlay=format=auto{hold}[{layer_label}]"
            )
    elif box_surface:
        face_label = f"textface{layer_index}"
        surface = (
            f"{box_surface}{face}[{face_label}];"
            f"[{box_label}][{face_label}]overlay=format=auto{hold}[{layer_label}]"
        )
    else:
        surface = f"{face}{hold}[{layer_label}]"
    composite = (
        f"[{input_label}][{layer_label}]overlay=x={left}:y={top}:eof_action=pass:"
        f"enable='gte(t\\,{start})*lt(t\\,{end})'[{output_label}]"
    )
    return surface + ";" + composite, output_label


def _finish_filters(profile: Mapping[str, Any]) -> str | None:
    """Cadeia dos acabamentos globais de `profile` (vinheta, grão e máscara do letterbox), ou `None` sem eles.

    Entra uma vez no grafo, depois da montagem (concat e relógio global) e antes das camadas e das legendas,
    então texto e logo ficam sem grão nem vinheta e a faixa do letterbox fica por baixo deles. Nunca lê
    tempo nem número de quadro, por isso a preview, a full, as frações e a janela da revisão ao vivo
    produzem o mesmo quadro no mesmo instante:

    - vinheta: `dither=0`, porque o dither do filtro depende do quadro em que a janela recomeça e a faria
      divergir da full; ângulo de `schema.vignette_angle_rad` (0 não acrescenta o filtro);
    - grão: `noise` uniforme (`allf=u`, sem `t`) com semente fixa, um padrão único repetido em todos os
      quadros e em toda execução (estático por decisão: o temporal dependeria da posição do quadro);
    - letterbox: duas `drawbox` pretas de altura `2*round((ih - iw*100/239)/4)`, a faixa de 2.39:1 em
      `ih` e `iw` (sem número por canvas), arredondada a um par de pixels para não dividir a linha de
      croma do `yuv420p` e deixar as duas faixas iguais; é a mesma conta em qualquer resolução.
    """

    filters: list[str] = []
    vignette = profile.get("vignette")
    if vignette:
        filters.append(f"vignette=angle={_number(vignette_angle_rad(float(vignette)))}:dither=0")
    grain = profile.get("grain")
    if grain:
        filters.append(f"noise=alls={int(grain)}:allf=u:all_seed={GRAIN_SEED}")
    if profile.get("letterbox") == LETTERBOX_ASPECT_RATIO:
        width_terms, height_terms = LETTERBOX_RATIO_TERMS
        band = f"2*round((ih-iw*{height_terms}/{width_terms})/4)"
        filters.append(f"drawbox=x=0:y=0:w=iw:h={band}:color=black:t=fill")
        filters.append(f"drawbox=x=0:y=ih-{band}:w=iw:h={band}:color=black:t=fill")
    return ",".join(filters) or None


def _used_source_ids(
    document: Mapping[str, Any],
    timeline_segments: Sequence[Mapping[str, Any]] | None = None,
    window: TimeWindow | None = None,
) -> tuple[str, ...]:
    """Lista fontes usadas por segmentos, camadas e trilhas de `audio_tracks` na ordem estável de primeira referência.

    Com `window` ativa (render ao vivo) só entram as fontes que ainda alimentam `[T, fim]`
    (`windows.remaining_reads`): abrir um arquivo grande só para não ler nada dele custaria o
    tempo de abertura de cada fonte a cada início de stream.
    """

    return tuple(
        dict.fromkeys(
            source_id for source_id, _, _ in remaining_reads(document, timeline_segments, window)
        )
    )


def _media_layer_filter(
    input_label: str,
    layer: Mapping[str, Any],
    layer_index: int,
    inputs: _GraphInputs,
    canvas_width: int,
    canvas_height: int,
    skip_s: float = 0.0,
    review_source_origin: Fraction | None = None,
    color: _SourceColor | None = None,
) -> tuple[str, str]:
    """Dimensiona imagem ou trecho de vídeo e o sobrepõe sem mapear áudio da camada.

    Cor (phase 21): numa camada `type: "video"` cuja fonte tem faixa cheia ou `input_lut` (`color`), a faixa e a matriz
    entram antes do `format=rgba` e a LUT de conversão da fonte logo depois dele (`lut3d` preserva o alfa); o `look` é só
    do segmento. Imagem e fonte sem cor ficam como estavam.

    O recorte da camada de vídeo é deslocado pelo início da janela de decode; imagem
    nunca tem janela.

    No render ao vivo a partir de T, `skip_s` é o avanço da camada de vídeo que já começou antes de T: o
    recorte parte de `in_s + skip_s` e o PTS global o põe em T (`start_s + skip_s`).

    A imagem é um único quadro, decodificado, formatado e escalado uma vez, com PTS zero. O `overlay` com
    `eof_action=repeat` guarda esse quadro depois do fim do fluxo e o reaplica em todo quadro da montagem, e o
    `enable` decide quando ele aparece. Como o quadro tem PTS zero, ele já existe antes do primeiro quadro de
    qualquer janela (full, preview, revisão ao vivo a partir de T, scrub), sem depender da fase de T na grade.
    Antes o filtro `loop` repetia o quadro pela timeline inteira, o que fazia cada camada entregar e converter
    (RGBA para o formato do overlay) um quadro por quadro de saída mesmo fora do próprio intervalo. No S04E48
    (238 imagens, 2688x1512) isso mais que dobrava o tempo do grafo: em 150 s da montagem eram 152,0 s com o
    `loop`, 119,8 s assim e 68,5 s sem camadas, com os mesmos quadros (framemd5, medição de 2026-11-22).
    ponytail: cada camada ainda passa por um `overlay` em todo quadro e as imagens são abertas no início do grafo (os
    51,3 s restantes acima do sem camadas no S04E48, cerca de 24 s deles fixos na abertura), agrupar camadas por
    intervalo se episódios com muito mais camadas ficarem lentos.
    """

    left = min(canvas_width - 1, int(float(layer["x"]) * canvas_width))
    top = min(canvas_height - 1, int(float(layer["y"]) * canvas_height))
    right = min(canvas_width, math.ceil((float(layer["x"]) + float(layer["width"])) * canvas_width))
    bottom = min(canvas_height, math.ceil((float(layer["y"]) + float(layer["height"])) * canvas_height))
    width = max(1, right - left)
    height = max(1, bottom - top)
    fit = str(layer["fit"])
    scaled = f"media{layer_index}"
    output = f"vmedia{layer_index}"
    scale_mode = "decrease" if fit == "contain" else "increase"
    if layer["type"] == "video":
        in_s = float(layer["in_s"]) + skip_s
        input_index, offset = inputs.locate(str(layer["source_id"]), in_s)
        # `[i:v:0]` abaixo é o vídeo real da fonte, pela mesma invariante de `_video_segment_filter`
        # (a fonte HEVC de 10 bits vira RGBA de 8 bits em `format=rgba`).
        # O PTS global posiciona o primeiro frame do recorte na abertura da camada (em T, se ela já abriu).
        # Com a camada já aberta em T o tique é arredondado para BAIXO, como o `setpts` da full trunca `início/TB`: com
        # `round` o primeiro quadro dela ficava até meio tique depois do primeiro quadro da montagem (S04E52, 449 s:
        # 448,9818667 contra 448,981866) e o `overlay` o deixava sem a camada; o segundo quadro já a tinha.
        placement = (
            f"{_number(layer['start_s'])}/TB"
            if skip_s == 0
            else f"floor({_precise_number(float(layer['start_s']) + skip_s)}/TB)"
        )
        if review_source_origin is not None:
            source = (f"trim=start={_number(in_s - offset)}:end={_number(float(layer['out_s']) - offset)},"
                      f"setpts=PTS+{_clock_shift(offset - float(review_source_origin) + float(layer['start_s']))}")
        else:
            source = (
                f"trim=start={_number(in_s - offset)}:"
                f"end={_number(float(layer['out_s']) - offset)},"
                f"setpts=PTS-STARTPTS+{placement}"
            )
    else:
        input_index, _ = inputs.locate(str(layer["source_id"]), 0.0)
        source = "trim=end_frame=1,setpts=PTS-STARTPTS"
    layer_lut = f"{_lut3d(color.lut_path)}," if layer["type"] == "video" and color is not None and color.lut_path else ""
    layer_color = _layer_color_filters(color) if layer["type"] == "video" else ""
    filters = [
        f"[{input_index}:v:0]{source},{layer_color}format=rgba,{layer_lut}"
        f"scale=w={width}:h={height}:force_original_aspect_ratio={scale_mode}"
    ]
    if fit == "crop":
        filters.append(f",crop=w={width}:h={height}:x=(iw-ow)/2:y=(ih-oh)/2")
    # Posição exata de 1 pixel (2.17.0): o `overlay` sobre a montagem em 4:2:0 arredonda x e y a pixel par, e a camada
    # saía até 1 pixel fora de `left` e `top` (ou do centro, no `contain`). Em vez de converter a montagem para 4:4:4 (a
    # ida e volta suaviza o croma de TODOS os quadros, inclusive fora da camada), a camada RGBA ganha uma borda
    # transparente: `dx` e `dy` (o pixel ímpar) à esquerda e em cima e, no `contain`, a folga que centraliza o quadro na
    # caixa. O overlay entra então em `left - dx` e `top - dy`, pares, e o conteúdo visível cai exatamente no pixel pedido.
    # Camada `crop` em posição par não ganha borda e o texto do grafo é o de antes. O `format=rgba` antes do `pad` é
    # obrigatório: sem ele o FFmpeg negocia `yuva420p` para o `pad` (o formato que o overlay pede), e em 4:2:0 o próprio
    # `pad` arredonda a borda a par. O `max` cobre o `decrease`, que pode sair 1 pixel maior que a caixa no arredondamento.
    dx, dy = left % 2, top % 2
    if fit != "crop" or dx or dy:
        box_width, box_height = f"max(iw\\,{width})", f"max(ih\\,{height})"
        filters.append(
            f",format=rgba,pad=w={box_width}+{dx}:h={box_height}+{dy}:"
            f"x={dx}+({box_width}-iw)/2:y={dy}+({box_height}-ih)/2:color=black@0"
        )
    filters.append(f"[{scaled}]")
    x, y = str(left - dx), str(top - dy)
    start = _number(layer["start_s"])
    end = _number(layer["end_s"])
    # Imagem: quadro único guardado pelo overlay (docstring). Vídeo: acaba no fim do recorte.
    eof_action = "repeat" if layer["type"] == "image" else "pass"
    filters.append(
        f";[{input_label}][{scaled}]overlay=x={x}:y={y}:eof_action={eof_action}:"
        f"enable='gte(t\\,{start})*lt(t\\,{end})'[{output}]"
    )
    return "".join(filters), output




def _positioned_segment_audio(
    segment: Mapping[str, Any], timeline: Mapping[str, Any], inputs: _GraphInputs,
    index: int, window: TimeWindow, start_s: float,
) -> tuple[str, str] | None:
    """Monta e posiciona um grupo com as mesmas regras para full e revisão contínua."""
    if segment["audio"]["mode"] == "mute":
        return None
    audio_start = float(timeline["audio_start_s"])
    skip = window.skip(audio_start, float(timeline["audio_end_s"]))
    group = None if skip is None else _audio_segment_filter(
        segment, inputs, index, float(timeline["audio_duration_s"]), skip,
        float(timeline.get("crossfade_in_s", 0)), float(timeline.get("crossfade_out_s", 0)))
    if group is None:
        return None
    position = max(0.0, audio_start - start_s) if start_s else audio_start
    return group, _position_audio_group(f"aseg{index}", position, index)


def build_review_audio_graph(
    document: Mapping[str, Any], validation: Mapping[str, Any], start_s: float,
    audio_gain_db: float | None = None,
    *,
    processed: bool = True,
) -> FfmpegGraph:
    """Monta exclusivamente o mix contínuo restante com os filtros comuns da full.

    `audio_gain_db` é o ganho estático de normalização (`_audio_processing_filters`); com `None` o grafo mede o próprio mix.
    `processed=False` para no `aglobal`, antes do ganho e do limiter: é o mix que `render/loudness.py` grava uma vez em PCM
    e sobre o qual aplica `audio_processing_graph` a cada passada da malha (o mesmo resultado, sem decodificar as fontes de
    novo).

    O mix é o da full: os grupos dos segmentos e as trilhas de `audio_tracks` (`_positioned_audio_tracks`) somam no
    `amix` global antes da normalização e do limiter, então `render/loudness.py` mede o mix com as trilhas. Plano com
    todos os segmentos `mute` e trilhas tem áudio; sem segmentos audíveis nem trilhas o grafo é vazio.

    A origem é fria em T e segue até o fim; não cria um normalizador por bloco.
    Somente fontes de trilhas audíveis entram nas leituras e nenhum ramo visual é aberto.
    """
    document = _with_audio_tracks(document, validation)
    window = TimeWindow(start_s)
    segments = validation["timeline"]["segments"]
    source_order: list[str] = []
    for segment, timeline in zip(document["segments"], segments, strict=True):
        if segment["audio"]["mode"] == "mute":
            continue
        skip = window.skip(float(timeline["audio_start_s"]), float(timeline["audio_end_s"]))
        if skip is not None:
            for track in segment["audio"]["tracks"]:
                if track_in_s(track, skip) is not None:
                    source_order.append(str(track["source_id"]))
    for track in document.get("audio_tracks", ()):
        skip = window.skip(float(track["start_s"]), float(track["end_s"]))
        if skip is not None and track_in_s(track, skip) is not None:
            source_order.append(str(track["source_id"]))
    order = tuple(dict.fromkeys(source_order))
    records = {str(record["id"]): record for record in validation["sources"]}
    inputs = _GraphInputs(order, plan_decode_windows(document, records, order, segments, window))
    parts: list[str] = []
    labels: list[str] = []
    for index, (segment, timeline) in enumerate(zip(document["segments"], segments, strict=True)):
        group = _positioned_segment_audio(segment, timeline, inputs, index, window, start_s)
        if group is not None:
            parts.extend(group)
            labels.append(f"apos{index}")
    track_parts, track_labels = _positioned_audio_tracks(document, inputs, window, start_s, validation)
    parts.extend(track_parts)
    labels.extend(track_labels)
    if not labels:
        return FfmpegGraph("", "", None, tuple(inputs.source_ids), False, tuple(inputs.windows))
    mix, label = _global_audio_filter(
        labels, float(validation["timeline"]["duration_seconds"]) - start_s,
        validation["audio_processing"].get("filter"),
    )
    parts.extend(mix)
    if processed:
        processing, label = _audio_processing_filters(label, validation["audio_processing"], audio_gain_db)
        parts.extend(processing)
    return FfmpegGraph(";".join(parts), "", label, tuple(inputs.source_ids), True, tuple(inputs.windows))


AUDIO_BATCH_SAMPLES = 4096
"""Amostras por quadro com que o áudio de uma entrada chega ao leque de ramos em `batched_audio_inputs`.

O AAC decodificado sai em quadros de 1.024 amostras, e cada quadro atravessa todos os ramos que leem a entrada (um por
faixa de segmento): o custo do mix crescia com cortes x duração. Medido em 2026-11-28 (fonte 4K sintética de 60 s, 120
cortes, `docs/estudo-velocidade-revisao.md`): 2,81 s no grafo de sempre, 0,61 s com 4.096, 0,65 s com 16.384 e 0,74 s
com 48.000, o PCM idêntico nos quatro."""

_AUDIO_INPUT_LABEL = re.compile(r"\[(\d+):a:0\]")


def batched_audio_inputs(graph: FfmpegGraph) -> FfmpegGraph:
    """Grafo de execução do mix só de áudio: cada entrada lida por dois ou mais ramos passa uma vez por `asetnsamples`.

    A entrada `[i:a:0]` usada por N ramos vira `[i:a:0]asetnsamples=n=AUDIO_BATCH_SAMPLES:p=0,asplit=N`, e cada ramo
    passa a ler a própria saída do `asplit`, na mesma ordem. Só o tamanho dos quadros muda: o `atrim` corta por amostra e
    os filtros seguintes (ganho, `aeval`, `aresample`, `amix`) trabalham amostra a amostra, então o PCM é byte a byte o
    do grafo de entrada (`tests/test_audio_batching.py`). `p=0` não completa o último quadro com silêncio. Entrada lida
    por um ramo só e grafo vazio voltam intactos.

    Uso: só na execução do mix da revisão e da medição de sonoridade (`live.prepare_review_audio`,
    `loudness.render_mix`). `build_review_audio_graph` devolve o grafo de sempre, porque é ele que as chaves do cache
    (`live.review_audio_key`, `loudness.gain_key`) e os digests de caracterização da 2.9.0 e da 2.11.0 leem; como o
    resultado é o mesmo, o áudio persistido e o `.gain` gravados antes continuam válidos.
    ponytail: a full e a preview (`build_ffmpeg_graph`) seguem com o leque de quadros de 1.024, porque aplicar aqui
    mudaria os digests da 2.13.0 e no render delas o gargalo é o vídeo; levar a elas se o áudio de um render longo pesar.
    """

    if not graph.filter_complex:
        return graph
    counts: dict[str, int] = {}
    for match in _AUDIO_INPUT_LABEL.finditer(graph.filter_complex):
        counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    shared = {index: count for index, count in counts.items() if count > 1}
    if not shared:
        return graph
    seen: dict[str, int] = {}

    def branch(match: re.Match[str]) -> str:
        """Troca cada leitura da entrada compartilhada pela próxima saída do `asplit` dela."""

        index = match.group(1)
        if index not in shared:
            return match.group(0)
        position = seen.get(index, 0)
        seen[index] = position + 1
        return f"[abatch{index}s{position}]"

    body = _AUDIO_INPUT_LABEL.sub(branch, graph.filter_complex)
    stages = [
        f"[{index}:a:0]asetnsamples=n={AUDIO_BATCH_SAMPLES}:p=0,asplit={count}"
        + "".join(f"[abatch{index}s{position}]" for position in range(count))
        for index, count in shared.items()
    ]
    return replace(graph, filter_complex=";".join([*stages, body]))


def audio_processing_graph(processing: Mapping[str, Any], gain_db: float | None) -> tuple[str, str]:
    """Só o ganho de normalização e o limiter (`_audio_processing_filters`) sobre a entrada `[0:a]`: `(grafo, rótulo)`.

    É a segunda metade de `build_review_audio_graph` aplicada ao mix já gravado (`processed=False`): a mesma cadeia, na
    mesma ordem e com os mesmos números, então o PCM que sai é o do grafo inteiro. Sem filtro algum (plano sem
    normalização nem limiter) devolve `anull`, para o rótulo existir.
    """

    filters, label = _audio_processing_filters("0:a", processing, gain_db)
    if not filters:
        return "[0:a]anull[aprocessed]", "aprocessed"
    return ";".join(filters), label


def build_ffmpeg_graph(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    *,
    canvas_width: int,
    canvas_height: int,
    windows: bool = False,
    time_window: TimeWindow | None = None,
    review_window: TimeWindow | None = None,
    review_rate: Fraction | None = None,
    review_frame_start: int | None = None,
    review_frame_end: int | None = None,
    review_origins: Mapping[int, Fraction] | None = None,
    review_layer_origins: Mapping[int, Fraction] | None = None,
    audio_gain_db: float | None = None,
) -> FfmpegGraph:
    """Cria o grafo completo de vídeo, áudio, concatenação e processamento final.

    `audio_gain_db` é o ganho estático de normalização do plano (`_audio_processing_filters`, decisão 2 da phase 15);
    `None` não aplica ganho, e sem `normalize_loudness` ele é ignorado.

    Áudio: cada segmento não `mute` vira um grupo e cada trilha de `audio_tracks` (phase 17) vira um ramo próprio
    (`_positioned_audio_tracks`); todos somam no `amix` global (`_global_audio_filter`) antes da normalização e do limiter,
    inclusive sob segmentos `mute`. Plano com todos os segmentos `mute` e trilhas tem áudio. Sem `audio_tracks` o grafo e o
    comando são os da 2.8.0, byte a byte. Corte J ou L com `crossfade: true` (phase 18) põe `afade curve=qsin` na saída dos
    dois grupos vizinhos, antes do `amix` global (`_crossfade_filters`); sem o campo o grafo é o da 2.9.0, byte a byte.
    `audio_processing.ducking` (phase 19) reduz só as trilhas `role: music` sob a fala em `validation["_ducking_speech"]`,
    também antes do `amix` global (`_positioned_audio_tracks`); sem ducking o grafo é o da 2.11.0, byte a byte.

    Com `windows=True`, cada fonte de vídeo que ganha com a decodificação seletiva passa
    a ter uma entrada por janela (`render/windows.py`); sem ganho o grafo é o mesmo de
    `windows=False`. Os tempos do plano nunca mudam, só os recortes do grafo.

    O `size_px` do texto é definido na largura da full (decisão 11 da phase 5), lida de
    `validation["profile"]["full_width"]`, a mesma fonte do canvas que `render/full.py` usa. A
    full tem `canvas_width` igual a ela e renderiza o valor declarado; a preview, de canvas
    menor, escala o corpo da fonte pela razão das larguras. O mesmo vale para os pixels de
    `shadow` e `outline` das camadas de texto, lidos já normalizados de `validation["_text_styles"]`.

    `time_window` (T1 da phase 7, render ao vivo) faz o grafo produzir só `[T, fim]` da timeline, com o
    primeiro quadro e a primeira amostra em T, sem tocar nos tempos do plano nem processar o trecho
    anterior. Cada item da timeline pergunta a `TimeWindow.skip` quanto do seu começo já passou: o que
    acabou antes de T sai do grafo (e suas fontes das entradas); o que contém T começa em `in_s + skip`
    (segmento, trilha sem `loop`, camada de vídeo) com `motion` e `reframe` na posição do instante
    real; o que começa depois fica como está. O relógio dos quadros volta à timeline global entre a
    concatenação e as camadas (o `enable` delas é em tempo global) e é zerado só no fim, e o áudio dos
    grupos é posto em `início - T`. Sem `time_window` o grafo é o mesmo de sempre, byte a byte.
    Em T=0 os recortes são os da full, mas o ao vivo pode abrir uma entrada extra para uma fonte
    reutilizada fora de ordem, preservando o seek do primeiro uso. A comparação quadro a quadro
    e amostra a amostra com a full prova que a política de entradas não altera o conteúdo.

    Grade de quadros do plano (2.25.0): com a taxa da primeira fonte conhecida (`timeline_frame_rate`), cada ramo de
    vídeo passa por `_frame_grid_chain` e ocupa as vagas `ceil(início × taxa)` a `ceil(fim × taxa)`, na full, na preview,
    no ao vivo e (com os índices dela) na revisão; o vídeo segue o plano, como o áudio, e um trecho com janela de tempo
    que começa num corte tem os mesmos quadros crus que o grafo inteiro nas mesmas vagas (render em trechos,
    `render/chunks.py`). Os goldens de versões anteriores comparam o texto sem ela (`tests/support.py::without_frame_grid`).

    `profile.vignette`, `profile.grain` e `profile.letterbox` (phase 13) entram uma vez, depois da
    montagem e do relógio global e antes das camadas e das legendas (`_finish_filters`); sem eles o
    grafo é o anterior, byte a byte.

    Cor (phase 21): com cor ativa (`plan.validation.color_active`) a faixa cheia vira faixa de TV, a LUT de conversão da
    fonte (`input_lut`) e o `look` do segmento entram em cada ramo (`_video_segment_filter`), a LUT da fonte também na
    camada de vídeo (`_media_layer_filter`) e o fim do vídeo recebe `COLOR_MARK` (BT.709/tv). Sem cor ativa nenhum desses
    filtros existe e o grafo, o comando e o `plan_sha256` são os da 2.13.0, byte a byte.
    """

    document = _with_audio_tracks(document, validation)
    window = time_window or TimeWindow(0.0)
    live_start = review_window.start_s if review_window is not None else (window.start_s if window.active else 0.0)
    text_reference_width = int(validation["profile"]["full_width"])
    timeline_segments = list(validation["timeline"]["segments"])
    # Grade de quadros do plano (2.25.0): a revisão traz a dela (`review_rate` e índices); a full, a preview e o ao vivo
    # usam a taxa da primeira fonte, a mesma do `-r` da saída. Sem taxa conhecida não há grade e o grafo é o de antes.
    plan_grid = None if review_window is not None else timeline_frame_rate(document, validation)
    window_first_slot: int | None = None
    # Instante em que o vídeo da janela começa no relógio global. Fora da grade é o T; na grade é o instante exato da vaga
    # em que a janela começa, o mesmo `pts` que a full dá a esse quadro, e não o T arredondado a 6 casas, para as camadas
    # e o texto (`enable` em tempo global) verem o mesmo instante que veem na full. O áudio continua começando em T.
    video_start = live_start
    if plan_grid is not None and window.active:
        window_first_slot = _window_first_slot(timeline_segments, window, plan_grid)
        if window_first_slot is not None:
            video_start = float(Fraction(window_first_slot) / plan_grid)
    source_order = _used_source_ids(document, timeline_segments, window)
    source_records = {str(record["id"]): record for record in validation["sources"]}
    source_colors = _color_sources(document, validation)
    inputs = _GraphInputs(
        source_order,
        # A presença explícita distingue o ao vivo em T=0 da preview/full, cuja política não muda.
        plan_decode_windows(document, source_records, source_order, timeline_segments, time_window)
        if windows
        else {},
    )
    segments = list(document["segments"])
    has_audio = any(segment["audio"]["mode"] != "mute" for segment in segments) or bool(document.get("audio_tracks"))
    parts: list[str] = []
    video_labels: list[str] = []
    audio_group_labels: list[str] = []

    for segment_index, (segment, timeline_segment) in enumerate(
        zip(segments, timeline_segments, strict=True)
    ):
        video_skip = window.skip(float(timeline_segment["start_s"]), float(timeline_segment["end_s"]))
        if review_window is not None and review_window.skip(float(timeline_segment["start_s"]), float(timeline_segment["end_s"])) is None:
            video_skip = None
        if video_skip is not None:
            source_record = source_records[str(segment["video"]["source_id"])]
            source_frame_rate = source_record["video_frame_rate"]
            parts.append(
                _video_segment_filter(
                    segment,
                    inputs,
                    segment_index,
                    canvas_width,
                    canvas_height,
                    float(source_frame_rate) if source_frame_rate is not None else None,
                    timeline_segment.get("reframe"),
                    video_skip,
                    review_source_origin=review_origins[segment_index] if review_origins is not None else None,
                    color=source_colors.get(str(segment["video"]["source_id"])),
                    look=_segment_look(timeline_segment, validation) if source_colors else None,
                    grid=plan_grid is not None,
                )
            )
            video_chain = segment["video"].get("filter")
            if video_chain:
                # Filtro livre do segmento (PLAN-03) no fim do ramo, antes da grade da revisão e do `concat`: o ramo passa
                # a sair em `v{i}user` e a cadeia fechada pelas invariantes devolve `v{i}`.
                branch_label = f"[v{segment_index}]"
                if not parts[-1].endswith(branch_label):
                    raise ValueError("ramo de vídeo sem o rótulo esperado")
                parts[-1] = parts[-1][: -len(branch_label)] + f"[v{segment_index}user]"
                parts.append(_user_video_chain(
                    f"v{segment_index}user", f"v{segment_index}", str(video_chain).strip(), canvas_width, canvas_height,
                ))
            segment_first_s = Fraction(str(timeline_segment["start_s"]))
            segment_end_s = Fraction(str(timeline_segment["end_s"]))
            if review_window is not None and review_rate is not None:
                # Quantiza cada segmento na grade global antes do concat. O PTS original e
                # o pre-roll desde o keyframe preservam a fase mesmo com taxas diferentes.
                if review_frame_start is None or review_frame_end is None:
                    raise ValueError("indices da janela de revisao ausentes")
                # Primeiro quadro da grade que o segmento ocupa, independente da janela pedida: é nele
                # que o primeiro quadro da fonte (o de `review_origins`) é ancorado, de modo que o
                # segmento tenha o mesmo conteúdo por quadro em qualquer janela que o contenha.
                segment_first = math.ceil(segment_first_s * review_rate)
                first = max(review_frame_start, segment_first)
                last = min(review_frame_end, math.ceil(segment_end_s * review_rate))
                # Motion e reframe zeram o relógio após o overlay; devolvem a fase local.
                local_shift = 0.0
                if video_skip and (timeline_segment.get("reframe") is not None or "motion" in segment["video"]):
                    local_shift = video_skip + float(segment["video"]["in_s"]) - review_origins[segment_index]
                # O primeiro quadro da fonte do segmento (`review_origins`) é ancorado no instante do
                # primeiro quadro da grade que o segmento ocupa, não no `start_s` do plano. O plano grava
                # `start_s` com 6 casas, que cai alguns décimos de microssegundo depois do instante de um
                # quadro quando o corte é "no quadro" (S04E41: 1412,00002 quadros); ancorado em `start_s`,
                # o `fps` arredondava o primeiro quadro para a vaga anterior, do segmento anterior, e o
                # `trim` abaixo o descartava: um quadro omitido aqui e o último do segmento anterior
                # repetido pelo `tpad`. Ancorado, o segmento ocupa a grade em ordem, e o `tpad` repõe só a
                # vaga que o plano arredondado deixa no fim quando a fonte tem um quadro a menos que a grade.
                # Desde a 2.25.0 a full segue a mesma grade (ramo abaixo), então a revisão e a full mostram o
                # mesmo quadro na mesma vaga também nesse caso.
                global_shift = float(Fraction(segment_first) / review_rate) + local_shift
                parts.append(_frame_grid_chain(segment_index, global_shift, review_rate, first, last))
                video_labels.append(f"vgrid{segment_index}")
            elif plan_grid is not None:
                # Full, preview e ao vivo (2.25.0): o segmento ocupa as vagas `ceil(início × taxa)` a
                # `ceil(fim × taxa)` do plano, com o primeiro quadro mantido pelo `trim` ancorado na primeira, como na
                # revisão. Antes o vídeo seguia o relógio do `concat`, que um segmento de taxa diferente da saída
                # empurrava para além do corte (S04E54: 2 quadros atrás do áudio, que segue o plano). Com T no meio do
                # segmento, o primeiro quadro mantido é o de `in_s + skip`, que na full ocupa a vaga
                # `início + round(skip × taxa)`. O ramo sai do `trim` com o relógio zerado (`setpts=PTS-STARTPTS`,
                # também depois do `overlay` de `motion` e `reframe`), então o deslocamento é só o da vaga.
                segment_first = math.ceil(segment_first_s * plan_grid)
                first = segment_first + (round(Fraction(str(video_skip)) * plan_grid) if video_skip else 0)
                last = math.ceil(segment_end_s * plan_grid)
                parts.append(_frame_grid_chain(
                    segment_index, float(Fraction(first) / plan_grid), plan_grid, first, last,
                ))
                video_labels.append(f"vgrid{segment_index}")
            else:
                video_labels.append(f"v{segment_index}")
        if has_audio:
            group = _positioned_segment_audio(segment, timeline_segment, inputs, segment_index, window, live_start)
            if group is not None:
                parts.extend(group)
                audio_group_labels.append(f"apos{segment_index}")
    if has_audio:
        track_parts, track_labels = _positioned_audio_tracks(document, inputs, window, live_start, validation)
        parts.extend(track_parts)
        audio_group_labels.extend(track_labels)
    if window.active and not audio_group_labels:
        # Nenhum grupo de áudio alimenta a janela: a saída não tem trilha de áudio.
        has_audio = False

    concat_inputs = "".join(f"[{video_label}]" for video_label in video_labels)
    concat_video_label = "vconcat"
    parts.append(
        f"{concat_inputs}concat=n={len(video_labels)}:v=1:a=0[{concat_video_label}]"
    )

    video_label = concat_video_label
    if video_start:
        # A concatenação nasce em zero, que aqui é T; as camadas e o `enable` delas contam o tempo da
        # timeline, então o relógio global volta antes delas e é zerado só depois da última.
        parts.append(f"[{video_label}]setpts=PTS+{_clock_shift(video_start)}[vglobal]")
        video_label = "vglobal"
    finish = _finish_filters(document["profile"])
    if finish is not None:
        # Acabamento global sobre a montagem, abaixo das camadas e das legendas (ver `_finish_filters`).
        parts.append(f"[{video_label}]{finish}[vfinish]")
        video_label = "vfinish"
    profile_chain = document["profile"].get("filter")
    if profile_chain:
        # Filtro livre global (PLAN-03): sobre a montagem já acabada, abaixo das camadas e das legendas.
        parts.append(_user_video_chain(video_label, "vprofile", str(profile_chain).strip(), canvas_width, canvas_height))
        video_label = "vprofile"
    resolved_font_files = validation.get("_resolved_font_files", {})
    text_styles = validation.get("_text_styles", {})
    for layer_index, layer in enumerate(document["layers"]):
        layer_skip = (review_window or window).skip(float(layer["start_s"]), float(layer["end_s"]))
        if layer_skip is None:
            continue
        if layer["type"] == "text":
            font_file = resolved_font_files.get(str(layer["font"]))
            if not isinstance(font_file, str):
                raise ValueError("arquivo de fonte não resolvido")
            filter_part, video_label = _text_layer_filter(
                video_label,
                layer,
                layer_index,
                canvas_width,
                canvas_height,
                font_file,
                text_reference_width,
                text_styles.get(layer_index),
                window_start_s=video_start,
                surface_from_layer_start=review_window is not None,
            )
            parts.append(filter_part)
        elif layer["type"] in {"image", "video"}:
            filter_part, video_label = _media_layer_filter(
                video_label, layer, layer_index,
                inputs,
                canvas_width, canvas_height,
                (window.skip(float(layer["start_s"]), float(layer["end_s"]))
                 if review_window is not None and layer["type"] == "video" else layer_skip),
                review_source_origin=review_layer_origins.get(layer_index) if review_layer_origins is not None else None,
                color=source_colors.get(str(layer["source_id"])) if layer["type"] == "video" else None,
            )
            parts.append(filter_part)

    # Legendas não leem mídia: reaproveitam a superfície de texto, depois de todas as camadas.
    # Índices posteriores aos das camadas evitam colisão dos labels; a ordem dos itens é editorial.
    captions = validation.get("_captions")
    if captions is not None:
        style = captions["style"]
        font_file = resolved_font_files.get(str(style["font"]))
        if not isinstance(font_file, str):
            raise ValueError("arquivo de fonte não resolvido")
        ordered = sorted(captions["occurrences"], key=lambda occurrence: occurrence["item"])
        for caption_index, occurrence in enumerate(ordered, start=len(document["layers"])):
            if (review_window or window).skip(float(occurrence["start_s"]), float(occurrence["end_s"])) is None:
                continue
            layer = {**style, **occurrence, "text": captions["items"][occurrence["item"] - 1]["text"]}
            filter_part, video_label = _text_layer_filter(
                video_label, layer, caption_index, canvas_width, canvas_height,
                font_file, text_reference_width, style, anchor_bottom=True,
                window_start_s=video_start, surface_from_layer_start=review_window is not None,
            )
            parts.append(filter_part)
    if video_start:
        parts.append(f"[{video_label}]setpts=PTS-STARTPTS[vlive]")
        video_label = "vlive"
    if window.end_s is not None and review_window is None:
        # A janela genérica corta o resultado comum; a revisão já corta por índices exatos. Na grade do plano o corte é
        # pelo número de vagas até `ceil(fim × taxa)`, o mesmo limite do último segmento, e não por duração: com o fim
        # num corte, o trecho termina exatamente onde o próximo trecho começa (render da full em trechos).
        if plan_grid is not None and window_first_slot is not None:
            frame_count = math.ceil(Fraction(str(window.end_s)) * plan_grid) - window_first_slot
            parts.append(f"[{video_label}]trim=end_frame={frame_count}[vbounded]")
        else:
            parts.append(f"[{video_label}]trim=duration={_precise_number(window.end_s - video_start)}[vbounded]")
        video_label = "vbounded"
    if source_colors:
        # Cor ativa: a saída declara BT.709/tv (decisão 3 da phase 21); sem cor ativa o grafo termina como sempre.
        parts.append(f"[{video_label}]{COLOR_MARK}[vmarked]")
        video_label = "vmarked"

    audio_label: str | None = None
    if has_audio:
        audio_end = (
            min(float(validation["timeline"]["duration_seconds"]), window.end_s)
            if window.end_s is not None else float(validation["timeline"]["duration_seconds"])
        )
        global_audio_filters, audio_label = _global_audio_filter(
            audio_group_labels,
            audio_end - live_start,
            validation["audio_processing"].get("filter"),
        )
        parts.extend(global_audio_filters)
        processing_filters, audio_label = _audio_processing_filters(
            audio_label,
            validation["audio_processing"],
            audio_gain_db,
        )
        parts.extend(processing_filters)

    return FfmpegGraph(
        filter_complex=";".join(parts),
        video_label=video_label,
        audio_label=audio_label,
        input_source_ids=tuple(inputs.source_ids),
        input_windows=tuple(inputs.windows),
        has_audio=has_audio,
    )
