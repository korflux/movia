"""Construção determinística do grafo de filtros usado pela preview, pela full e pelo render ao vivo."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
import textwrap
from typing import Any

from ..plan.schema import (
    GRAIN_SEED,
    LETTERBOX_ASPECT_RATIO,
    LETTERBOX_RATIO_TERMS,
    vignette_angle_rad,
)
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


def _layer_text(value: str, *, wrap: bool, size_px: int, box_width: int) -> str:
    """Quebra linhas pela largura da caixa, preservando quebras explícitas.

    `size_px` e `box_width` são sempre os da full (referência do plano, decisão 11 da phase 5):
    a preview escala só o corpo da fonte (`_scaled_font_size`) e quebra nos mesmos pontos da full.
    """

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    if not wrap:
        return normalized

    # ponytail: largura média aproxima fontes proporcionais; medir glifos quando a quebra precisa for necessária.
    character_width = max(1.0, size_px * 0.6)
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
            f"d={_number(segment_duration)}{background_clock}[{background_label}]"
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
) -> str:
    """Corta um vídeo e normaliza sua imagem para o canvas do perfil (qualquer proporção).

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
    ponytail: fonte HDR (HLG, PQ, BT.2020) sai sem tone mapping e aparece lavada, adicionar tone
    mapping quando uma fonte HDR real precisar sair fiel.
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
            f"[{input_index}:v:0]{','.join(filters)}[{base_label}];"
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
            f"[{input_index}:v:0]{','.join(filters)}[{base_label}];"
            f"{motion_graph};[{motion_label}]format=yuv420p[v{segment_index}]"
        )
    filters.append("format=yuv420p")
    return f"[{input_index}:v:0]{','.join(filters)}[v{segment_index}]"


def _audio_track_filter(
    track: Mapping[str, Any],
    inputs: _GraphInputs,
    segment_index: int,
    track_index: int,
    required_duration: float,
    skip_s: float = 0.0,
) -> str | None:
    """Corta, repete quando solicitado, aplica ganho e cobre a janela global do grupo.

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
            "aresample=48000:async=0",
            "aformat=sample_rates=48000:channel_layouts=stereo",
        ]
    )
    label = f"a{segment_index}t{track_index}"
    return f"[{input_index}:a:0]{','.join(filters)}[{label}]"


def _audio_segment_filter(
    segment: Mapping[str, Any],
    inputs: _GraphInputs,
    segment_index: int,
    required_duration: float,
    skip_s: float = 0.0,
) -> str | None:
    """Monta o grupo de áudio sem incluir implicitamente o áudio do vídeo exibido.

    `skip_s` é o avanço do render ao vivo dentro da janela de áudio do grupo. O grupo cujas trilhas
    já acabaram antes de T devolve `None` e sai do mix (nada dele é audível depois de T).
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

    if len(track_labels) == 1:
        parts.append(f"[{track_labels[0]}]anull[{output_label}]")
    else:
        inputs = "".join(f"[{label}]" for label in track_labels)
        parts.append(
            f"{inputs}amix=inputs={len(track_labels)}:duration=longest:"
            f"dropout_transition=0:normalize=0[{output_label}]"
        )
    return ";".join(parts)


def _position_audio_group(input_label: str, start_s: float, group_index: int) -> str:
    """Desloca um grupo para a timeline global sem alterar seu ganho explícito."""

    if start_s < 0:
        raise ValueError("janela de áudio negativa")
    output_label = f"apos{group_index}"
    if start_s <= 0:
        return f"[{input_label}]anull[{output_label}]"
    delay = _number(start_s * 1000)
    return f"[{input_label}]adelay={delay}|{delay}[{output_label}]"


def _global_audio_filter(
    group_labels: list[str],
    timeline_duration: float,
) -> tuple[list[str], str]:
    """Mixa grupos posicionados e recorta o resultado exatamente à timeline visual."""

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
    parts.append(
        f"[{mixed_label}]atrim=start=0:end={_number(timeline_duration)},"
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
    """Escala um valor de estilo em pixels (`shadow`, `outline`) da largura da full para o canvas.

    Mesma regra do corpo da fonte (`_scaled_font_size`, decisão 18 da phase 5): na full devolve o
    valor declarado; na preview, o valor × razão das larguras arredondado, com magnitude mínima de 1
    para qualquer valor diferente de zero. O sinal é preservado (deslocamentos podem ser negativos)
    e o zero continua zero (deslocamento nulo num eixo).
    """

    if value == 0:
        return 0
    scaled = _scaled_font_size(abs(value), canvas_width, reference_width)
    return scaled if value > 0 else -scaled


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
) -> str:
    """Monta um `drawtext` do texto da camada, com contorno (`borderw`/`bordercolor`) opcional.

    Serve ao texto nítido e à cópia da sombra, que diferem só na cor, na posição e no contorno.
    Sem contorno o resultado é o `drawtext` de antes do estilo, byte a byte. As cores só chegam aqui
    depois de casar `HEX_COLOR_PATTERN` e `outline` traz a largura já escalada, inteira e validada.
    """

    border = f"borderw={outline[0]}:bordercolor={outline[1]}:" if outline else ""
    return (
        f"drawtext=fontfile='{_escape_filter_value(font_file)}':fontsize={font_size}:"
        f"fontcolor={color}:{border}text='{_escape_filter_value(text)}':expansion=none:"
        f"text_align={align}:x={x}:y={y}"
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

    `style` é o `shadow`/`outline` já validado e normalizado da camada (`validation["_text_styles"]`).
    O contorno é o `borderw` do `drawtext`. A sombra é uma segunda superfície RGBA da caixa com a
    cópia do texto (e do contorno) na cor da sombra, deslocada, desfocada por `gblur` e com o alfa
    multiplicado pela opacidade, composta por `overlay` atrás do texto nítido. O rótulo de saída da
    superfície (`textlayerN`) é o mesmo com ou sem estilo, então o resto do grafo não muda; sem
    `style` o filtro é idêntico ao anterior ao estilo. Os valores em pixels do estilo são os da
    largura da full e a preview os escala como o `size_px` (`_scaled_style_pixels`).

    `anchor_bottom` serve às legendas: o bloco inteiro termina na base da caixa, mesmo
    quando a quantidade de linhas muda. Camadas mantêm a posição original no topo.

    Superfície estática: o texto não muda no tempo, então texto nítido, sombra, desfoque e a composição
    dos dois são feitos sobre UM quadro, e o `loop` repete esse quadro pronto só no intervalo visível,
    como a camada de imagem (`_media_layer_filter`). O primeiro quadro repetido cai na grade de 25 fps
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

    ponytail: sombra e contorno são recortados pela caixa da camada (a superfície tem o tamanho da
    caixa e o texto parte do canto superior esquerdo), então o contorno da primeira linha encosta
    no topo da caixa; dar folga à caixa, ou compor numa superfície maior que a caixa se isso
    incomodar.
    """

    left, right = _layer_span(layer["x"], layer["width"], canvas_width)
    top, bottom = _layer_span(layer["y"], layer["height"], canvas_height)
    box_width = max(1, right - left)
    box_height = max(1, bottom - top)
    reference_left, reference_right = _layer_span(layer["x"], layer["width"], reference_width)
    text = _layer_text(
        str(layer["text"]),
        wrap=bool(layer["wrap"]),
        size_px=int(layer["size_px"]),
        box_width=max(1, reference_right - reference_left),
    )
    font_size = _scaled_font_size(int(layer["size_px"]), canvas_width, reference_width)
    start = _number(layer["start_s"])
    end = _number(layer["end_s"])
    align = str(layer["align"])
    align_x = {"left": "0", "center": "(w-text_w)/2", "right": "w-text_w"}[align]
    align_y = "h-text_h" if anchor_bottom else "0"
    layer_label = f"textlayer{layer_index}"
    output_label = f"vtext{layer_index}"
    style = style or {}

    def scaled(value: int) -> int:
        """Valor de estilo em pixels da full convertido para o canvas renderizado."""

        return _scaled_style_pixels(value, canvas_width, reference_width)

    outline = None
    if "outline" in style:
        outline = (scaled(int(style["outline"]["width_px"])), str(style["outline"]["color"]))
    # Superfície do texto nítido: um único quadro `color` transparente do tamanho da caixa e o `drawtext`.
    single_frame = f"s={box_width}x{box_height}:r=25,trim=end_frame=1,format=rgba,"
    face = f"color=c=black@0:{single_frame}" + _drawtext_filter(
        font_file, font_size, str(layer["color"]), text, align, align_x, align_y, outline
    )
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
    if "shadow" in style:
        shadow = style["shadow"]
        shadow_color = str(shadow["color"])
        shadow_outline = (outline[0], shadow_color) if outline else None
        # A superfície nasce na cor da sombra (alfa 0) para o desfoque não escurecer a cor nas
        # bordas, e o texto é desenhado opaco: a opacidade entra uma única vez, no alfa, depois do
        # desfoque (com alfa no `drawtext` o miolo da letra e o contorno se somariam).
        shadow_surface = f"color=c={shadow_color}@0:{single_frame}" + _drawtext_filter(
            font_file, font_size, shadow_color, text, align,
            _signed_offset(align_x, scaled(int(shadow["offset_x_px"]))),
            _signed_offset(align_y, scaled(int(shadow["offset_y_px"]))),
            shadow_outline,
        )
        # O desfoque, passo caro (~30 ms de CPU por quadro numa caixa de 2473x212), roda uma vez só.
        blur = scaled(int(shadow["blur_px"]))
        if blur > 0:
            shadow_surface += f",gblur=sigma={_number(blur * SHADOW_SIGMA_PER_BLUR_PX)}"
        shadow_surface += f",colorchannelmixer=aa={_number(shadow['opacity'])}"
        shadow_label = f"textshadow{layer_index}"
        face_label = f"textface{layer_index}"
        surface = (
            f"{shadow_surface}[{shadow_label}];{face}[{face_label}];"
            f"[{shadow_label}][{face_label}]overlay=format=auto{hold}[{layer_label}]"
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
    """Lista fontes usadas por segmentos e camadas na ordem estável de primeira referência.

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
    timeline_duration: float,
    skip_s: float = 0.0,
    window_start_s: float = 0.0,
    review_source_origin: Fraction | None = None,
) -> tuple[str, str]:
    """Dimensiona imagem ou trecho de vídeo e o sobrepõe sem mapear áudio da camada.

    O recorte da camada de vídeo é deslocado pelo início da janela de decode; imagem
    nunca tem janela.

    No render ao vivo a partir de T (`window_start_s`), `skip_s` é o avanço da camada de vídeo que já
    começou antes de T: o recorte parte de `in_s + skip_s` e o PTS global o põe em T (`start_s +
    skip_s`). A imagem é decodificada, formatada e escalada uma vez; o filtro `loop` repete esse
    quadro já pronto, preservando alfa e a grade de 25 fps, inclusive no ao vivo a partir de T.

    Com T maior que zero (render ao vivo e revisão) o primeiro quadro da imagem fica no tick de 25 fps que
    contém T (`floor(T / TB)`), e não no mais próximo (`round`): com a fração de `T * 25` em 0,5 ou mais, o
    `round` mandava o primeiro quadro da imagem para depois de T e o `overlay` entregava o primeiro quadro
    do grafo sem a camada (a barra preta do S04E41 piscava na emenda das janelas, e o quadro de scrub e o
    stream legado perdiam a camada em metade dos instantes). A fase da grade de 25 é a mesma, e na full
    (T = 0) a imagem já existe em todo quadro e o filtro não muda.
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
        placement = (
            f"{_number(layer['start_s'])}/TB"
            if skip_s == 0
            else _clock_shift(float(layer["start_s"]) + skip_s)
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
    filters = [
        f"[{input_index}:v:0]{source},format=rgba,"
        f"scale=w={width}:h={height}:force_original_aspect_ratio={scale_mode}"
    ]
    if fit == "crop":
        filters.append(f",crop=w={width}:h={height}:x=(iw-ow)/2:y=(ih-oh)/2")
    if layer["type"] == "image":
        # Cache só depois das operações estáticas caras; nenhuma releitura da imagem por quadro.
        filters.append(
            f",loop=loop=-1:size=1:start=0,trim=duration={_number(timeline_duration - window_start_s)},"
            "setpts=PTS-STARTPTS"
            + (f"+floor({_precise_number(window_start_s)}/TB)" if window_start_s > 0 else "")
        )
    filters.append(f"[{scaled}]")
    x = str(left) if fit == "crop" else f"{left}+({width}-w)/2"
    y = str(top) if fit == "crop" else f"{top}+({height}-h)/2"
    start = _number(layer["start_s"])
    end = _number(layer["end_s"])
    filters.append(
        f";[{input_label}][{scaled}]overlay=x={x}:y={y}:eof_action=pass:"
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
        segment, inputs, index, float(timeline["audio_duration_s"]), skip)
    if group is None:
        return None
    position = max(0.0, audio_start - start_s) if start_s else audio_start
    return group, _position_audio_group(f"aseg{index}", position, index)


def build_review_audio_graph(
    document: Mapping[str, Any], validation: Mapping[str, Any], start_s: float,
    audio_gain_db: float | None = None,
) -> FfmpegGraph:
    """Monta exclusivamente o mix contínuo restante com os filtros comuns da full.

    `audio_gain_db` é o ganho estático de normalização (`_audio_processing_filters`); com `None` o grafo mede o próprio mix.

    A origem é fria em T e segue até o fim; não cria um normalizador por bloco.
    Somente fontes de trilhas audíveis entram nas leituras e nenhum ramo visual é aberto.
    """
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
    if not labels:
        return FfmpegGraph("", "", None, tuple(inputs.source_ids), False, tuple(inputs.windows))
    mix, label = _global_audio_filter(labels, float(validation["timeline"]["duration_seconds"]) - start_s)
    parts.extend(mix)
    processing, label = _audio_processing_filters(label, validation["audio_processing"], audio_gain_db)
    parts.extend(processing)
    return FfmpegGraph(";".join(parts), "", label, tuple(inputs.source_ids), True, tuple(inputs.windows))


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

    `profile.vignette`, `profile.grain` e `profile.letterbox` (phase 13) entram uma vez, depois da
    montagem e do relógio global e antes das camadas e das legendas (`_finish_filters`); sem eles o
    grafo é o anterior, byte a byte.
    """

    window = time_window or TimeWindow(0.0)
    live_start = review_window.start_s if review_window is not None else (window.start_s if window.active else 0.0)
    text_reference_width = int(validation["profile"]["full_width"])
    timeline_segments = list(validation["timeline"]["segments"])
    source_order = _used_source_ids(document, timeline_segments, window)
    source_records = {str(record["id"]): record for record in validation["sources"]}
    inputs = _GraphInputs(
        source_order,
        # A presença explícita distingue o ao vivo em T=0 da preview/full, cuja política não muda.
        plan_decode_windows(document, source_records, source_order, timeline_segments, time_window)
        if windows
        else {},
    )
    segments = list(document["segments"])
    has_audio = any(segment["audio"]["mode"] != "mute" for segment in segments)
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
                )
            )
            if review_window is not None and review_rate is not None:
                # Quantiza cada segmento na grade global antes do concat. O PTS original e
                # o pre-roll desde o keyframe preservam a fase mesmo com taxas diferentes.
                if review_frame_start is None or review_frame_end is None:
                    raise ValueError("indices da janela de revisao ausentes")
                # Primeiro quadro da grade que o segmento ocupa, independente da janela pedida: é nele
                # que o primeiro quadro da fonte (o de `review_origins`) é ancorado, de modo que o
                # segmento tenha o mesmo conteúdo por quadro em qualquer janela que o contenha.
                segment_first = math.ceil(Fraction(str(timeline_segment["start_s"])) * review_rate)
                first = max(review_frame_start, segment_first)
                last = min(review_frame_end, math.ceil(Fraction(str(timeline_segment["end_s"])) * review_rate))
                label = f"vgrid{segment_index}"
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
                # repetido pelo `tpad`. Ancorado, o segmento ocupa a grade em ordem, como a full, que
                # concatena os quadros que o `trim` mantém, e o `tpad` repõe só a vaga que o plano
                # arredondado deixa no fim quando a fonte tem um quadro a menos que a grade.
                # ponytail: nesse caso a revisão segue a grade do plano (repete o último quadro do
                # segmento) e fica um quadro atrás da full, que concatena sem repor e adianta o que vem
                # depois; manter a grade é o contrato de A19, mudar só se a grade passar a tolerar o
                # arredondamento de 6 casas do plano (ceil com folga de frações de quadro).
                global_shift = float(Fraction(segment_first) / review_rate) + local_shift
                # O último quadro cobre o intervalo até o corte. Um único quadro da grade
                # após `fps` fecha a borda fracionária, sem preencher uma fonte truncada
                # indefinidamente; o consumidor confere a contagem antes de publicar.
                parts.append(f"[v{segment_index}]setpts=PTS+{_precise_number(global_shift)}/TB,"
                             f"fps=fps={review_rate.numerator}/{review_rate.denominator}:eof_action=pass,tpad=stop_mode=clone:stop=1,"
                             f"trim=start_pts={first}:end_pts={last},setpts=PTS-STARTPTS[{label}]")
                video_labels.append(label)
            else:
                video_labels.append(f"v{segment_index}")
        if has_audio:
            group = _positioned_segment_audio(segment, timeline_segment, inputs, segment_index, window, live_start)
            if group is not None:
                parts.extend(group)
                audio_group_labels.append(f"apos{segment_index}")
    if window.active and not audio_group_labels:
        # Nenhum grupo de áudio alimenta a janela: a saída não tem trilha de áudio.
        has_audio = False

    concat_inputs = "".join(f"[{video_label}]" for video_label in video_labels)
    concat_video_label = "vconcat"
    parts.append(
        f"{concat_inputs}concat=n={len(video_labels)}:v=1:a=0[{concat_video_label}]"
    )

    video_label = concat_video_label
    if live_start:
        # A concatenação nasce em zero, que aqui é T; as camadas e o `enable` delas contam o tempo da
        # timeline, então o relógio global volta antes delas e é zerado só depois da última.
        parts.append(f"[{video_label}]setpts=PTS+{_clock_shift(live_start)}[vglobal]")
        video_label = "vglobal"
    finish = _finish_filters(document["profile"])
    if finish is not None:
        # Acabamento global sobre a montagem, abaixo das camadas e das legendas (ver `_finish_filters`).
        parts.append(f"[{video_label}]{finish}[vfinish]")
        video_label = "vfinish"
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
                window_start_s=live_start,
                surface_from_layer_start=review_window is not None,
            )
            parts.append(filter_part)
        elif layer["type"] in {"image", "video"}:
            filter_part, video_label = _media_layer_filter(
                video_label, layer, layer_index,
                inputs,
                canvas_width, canvas_height,
                float(validation["timeline"]["duration_seconds"]),
                (window.skip(float(layer["start_s"]), float(layer["end_s"]))
                 if review_window is not None and layer["type"] == "video" else layer_skip),
                live_start,
                review_source_origin=review_layer_origins.get(layer_index) if review_layer_origins is not None else None,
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
                window_start_s=live_start, surface_from_layer_start=review_window is not None,
            )
            parts.append(filter_part)
    if live_start:
        parts.append(f"[{video_label}]setpts=PTS-STARTPTS[vlive]")
        video_label = "vlive"
    if window.end_s is not None and review_window is None:
        # A janela genérica corta o resultado comum; a revisão já corta por índices exatos.
        parts.append(f"[{video_label}]trim=duration={_precise_number(window.end_s - live_start)}[vbounded]")
        video_label = "vbounded"

    audio_label: str | None = None
    if has_audio:
        audio_end = (
            min(float(validation["timeline"]["duration_seconds"]), window.end_s)
            if window.end_s is not None else float(validation["timeline"]["duration_seconds"])
        )
        global_audio_filters, audio_label = _global_audio_filter(
            audio_group_labels,
            audio_end - live_start,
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
