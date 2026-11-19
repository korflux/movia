"""Núcleo do render ao vivo da montagem (phase 7, T1): stream a partir de qualquer instante e quadro de scrub.

Responsabilidade: dado o plano já validado, montar os argumentos do FFmpeg que transmitem a montagem
do instante T até o fim, em MP4 fragmentado H.264/AAC no stdout, e o que extrai o quadro composto de
um instante. Não há HTTP aqui: o servidor da T3 só abre o processo, repassa o stdout e o encerra.

Mecanismo (UI-01): é o mesmo `build_ffmpeg_graph` da preview e da full, sem reimplementar efeito
algum. Mudam só o canvas (a full ou uma fração dela), as entradas (originais em `full`, proxy válido
nas frações), a janela de tempo (`TimeWindow`, que faz o grafo e as janelas de decode cobrirem só
`[T, fim]`, ver `ffmpeg_graph.build_ffmpeg_graph`) e o encoder, que aqui é o de transmissão. Em
`full` o vídeo cru e o PCM do grafo a partir de T são idênticos aos da full nos mesmos tempos
(`tests/test_live_stream.py`); a compressão do encoder de transmissão é a única diferença.

Pontos de extensão: `RESOLUTIONS` (frações do canvas), as constantes `LIVE_*` (encoder de transmissão,
fora dos presets da full) e `live_arguments`, que aceita qualquer saída no lugar do encoder (a prova
troca o encoder por `framemd5` para comparar antes de qualquer perda).

Fonte inteira (phase 7, T5): o modo Fonte da interface confere cada fonte de vídeo ou áudio do plano
fora da montagem. `prepare_source_live`, `source_stream_arguments` e `source_frame_arguments` fazem
uma transcodificação simples (um `-i`, sem grafo) da fonte a partir de T, com o mesmo encoder de
transmissão (`LIVE_*`) e a mesma seleção de proxy (`proxy.lookup_proxy`): `full` lê o original e as
frações, o proxy válido. O canvas é o da própria fonte (`source_canvas`), nunca o do perfil, porque a
conferência mostra o quadro inteiro, sem corte nem barras do `fit` da montagem.

Limitações conhecidas (o que `tests/test_live_stream.py` prova e o que não):
ponytail: a igualdade quadro a quadro com a full foi provada com fontes na taxa da saída (a do primeiro
segmento), em 25 e em 29,97 quadros; misturando taxas (medido com fontes de 25 e de 29,97 quadros) um
T dentro de um segmento de outra taxa, ou depois de um, pode cair num quadro vizinho
da full e a cauda ter 1 ou 2 quadros de diferença, porque a fase da escolha de quadros e o início de
cada segmento na full dependem dos quadros anteriores; medir a fase com FFprobe e compensar se a
divergência incomodar;
ponytail: T fora da grade de 48 kHz (29,97 quadros: 1.601,6 amostras por quadro) põe os grupos de áudio
seguintes a até uma amostra (21 microssegundos) da posição que têm na full, aceitável até a
interface exigir PCM idêntico nessa taxa;
ponytail: o `limiter` guarda estado e parte frio em T (medido: muda as primeiras centenas de amostras), então
com limiter ligado o áudio ao vivo a partir de T difere da full nessas amostras; a normalização, desde a phase 15,
é um ganho estático (`volume`, sem estado) igual ao da full, então só o limiter conta; o plano padrão (tudo
desligado) é o que a prova cobre; pré-aquecer o filtro com alguns segundos antes de T se o operador revisar
planos com limiter;
ponytail: fonte só de áudio não tem janela de decode, então T tardio numa trilha longa decodifica o
começo dela para descartá-lo, estender `plan_decode_windows` às fontes de áudio se isso pesar;
ponytail: fonte de áudio que não é 48 kHz passa pelo `aresample` com o filtro frio em T (medido a 44,1 kHz:
as primeiras 12 amostras depois de T diferem da full, que o tem aquecido).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import functools
import hashlib
import math
import json
from fractions import Fraction
import os
from pathlib import Path
import stat
import subprocess
import threading
from types import MappingProxyType
from typing import Any

from .. import dependencies, process
from ..contracts import EXIT_CODES, CliError
from ..plan.schema import MAX_MAX_FULL_WIDTH
from ..workdir import PreviewLayout, _ensure_directory, resolve_plan, validate_workdir
from .ffmpeg_graph import FfmpegGraph, build_ffmpeg_graph, build_review_audio_graph
from .preview import (
    _build_ffmpeg_arguments,
    _cleanup_filter_script,
    _create_filter_script,
    _number,
    _select_proxies,
)
from .proxy import lookup_proxy
from .windows import TimeWindow


RESOLUTION_DIVISORS: Mapping[str, int] = MappingProxyType({"full": 1, "1/2": 2, "1/3": 3, "1/4": 4})
"""Divisor das duas dimensões do canvas da full por resolução do player; a ordem é a do seletor."""

RESOLUTIONS = tuple(RESOLUTION_DIVISORS)
"""Allowlist de resolução do player: `full` é o canvas da full, as frações leem o proxy válido."""

DEFAULT_FRAME_RATE = 25.0
"""Taxa de saída quando a fonte do primeiro segmento não informa a sua (a mesma do `color` do grafo)."""

LIVE_VIDEO_ENCODER = "libx264"
LIVE_VIDEO_PRESET = "veryfast"
LIVE_VIDEO_TUNE = "zerolatency"
LIVE_VIDEO_CRF = 28
LIVE_KEYFRAME_INTERVAL_S = 0.5
"""Encoder de transmissão: constantes próprias, fora de `QUALITY_PRESETS` (a full não é tocada).

`zerolatency` tira o lookahead e os B-frames que atrasariam o primeiro quadro, e o intervalo curto de
quadros-chave dá um fragmento a cada meio segundo, que é o que o `<video>` precisa para mostrar
o primeiro quadro e para buscar dentro do que já chegou. O CRF 28 troca qualidade por velocidade:
o player é para conferir a montagem, a qualidade final é a da full.
"""

LIVE_AUDIO_BITRATE = "128k"
LIVE_AUDIO_SAMPLE_RATE = 48_000
"""Taxa do encoder AAC, também exigida no metadado de priming da revisão."""

LIVE_MOVFLAGS = "+frag_keyframe+empty_moov+default_base_moof"
"""MP4 fragmentado: o `moov` vazio sai na hora e cada quadro-chave fecha um fragmento reproduzível."""

SCRUB_JPEG_QUALITY = 3
"""Qualidade MJPEG do quadro de scrub (`-q:v`, 2 a 31, menor é melhor): leve para o navegador."""

SCRUB_TIMEOUT_S = 30.0
"""Prazo da extração de um quadro; passado isso o FFmpeg é encerrado e o pedido falha."""

SOURCE_VIEW_KINDS = ("video", "audio")
"""Tipos de fonte que o modo Fonte confere: imagem estática não tem tempo nem som e fica fora."""

SOURCE_SEEK_SLACK_S = 0.001
"""Recuo do `-ss` da fonte antes do quadro pedido.

O primeiro quadro do stream da fonte é o primeiro com `pts` a partir do `-ss`. Pedir exatamente a posição
`n / fps` deixaria o `pts` real, que a taxa arredondada dos metadados nunca reproduz por inteiro, cair
um microssegundo antes e descartar o quadro n; 1 ms é muito menos que um quadro e muito mais que esse erro.
"""

SOURCE_MAX_SIDE = MAX_MAX_FULL_WIDTH
"""Maior lado da imagem do stream da fonte em `full`: o teto de canvas que o produto já gera (UHD).

As fontes aceitas chegam a 8.192 pixels; transcodificar 8K ao vivo não acompanha o tempo real e
navegador nenhum decodifica H.264 desse tamanho, então `full` reduz a fonte maior que isso (sem corte).
"""

_FRAME_EPSILON = 1e-9
"""Folga contra erro de ponto flutuante ao converter segundos em índice de quadro."""


def _error(code: str, message: str, exit_code: int) -> CliError:
    """Cria erros públicos do render ao vivo sem expor comandos ou stderr do FFmpeg."""

    return CliError(code=code, message=message, exit_code=exit_code)


@dataclass(frozen=True)
class LiveRender:
    """Um render ao vivo pronto para virar comando: grafo, entradas e instante efetivo.

    `start_s` é o primeiro quadro da saída (o T pedido, na grade de quadros) e o timecode do player é
    `start_s` mais o tempo do stream; `duration_s` vai desse quadro ao fim da montagem. `proxy_sources`
    são as fontes lidas pelo proxy (indicador "Proxy" da interface); vazio em `full`.
    """

    graph: FfmpegGraph
    source_records: tuple[Mapping[str, Any], ...]
    resolution: str
    width: int
    height: int
    frame_rate: float
    start_s: float
    duration_s: float
    proxy_sources: tuple[str, ...]
    # A revisão conserva a razão e os índices exatos; o stream legado mantém o float.
    frame_rate_ratio: Fraction | None = None
    frame_count: int | None = None


@dataclass(frozen=True)
class ReviewPriming:
    """Atraso do mesmo encoder AAC, em amostras e na base de tempo observada."""

    samples: int
    time_base: Fraction

    @property
    def offset_seconds(self) -> Fraction:
        """Compensação única para a timeline do transporte fragmentado."""
        return -self.samples * self.time_base


def read_review_priming(stream: Any) -> ReviewPriming:
    """Lê cabeçalho framecrc limitado; o restante deve ser drenado enquanto o encoder roda.

    A saída tee usa um único encoder para o MP4 e o framecrc. Exigimos AAC, base
    igual a uma amostra, primeiro pacote negativo e segundo em zero; sem evidência
    consistente a revisão falha, nunca supõe o atraso observado em outra máquina.
    """
    headers: dict[str, str] = {}
    packets: list[tuple[int, int, int]] = []
    for _ in range(64):
        raw = stream.readline(4097)
        if not raw or len(raw) > 4096 or not raw.endswith(b"\n"):
            raise ValueError("metadados de priming ausentes ou invalidos")
        try:
            line = raw.decode("ascii").strip()
        except UnicodeDecodeError as error:
            raise ValueError("metadados de priming invalidos") from error
        if line.startswith("#") and ":" in line:
            key, value = line[1:].split(":", 1)
            headers[key.strip()] = value.strip()
        elif line and not line.startswith("#"):
            fields = [item.strip() for item in line.split(",")]
            try:
                if len(fields) < 5 or int(fields[0]) != 0:
                    raise ValueError
                packets.append((int(fields[1]), int(fields[2]), int(fields[3])))
            except ValueError as error:
                raise ValueError("pacote de priming invalido") from error
            if len(packets) == 2:
                break
    try:
        time_base = Fraction(headers["tb 0"])
        sample_rate = int(headers["sample_rate 0"])
        first, second = packets
        valid = (
            headers["media_type 0"] == "audio"
            and headers["codec_id 0"] == "aac"
            and sample_rate == LIVE_AUDIO_SAMPLE_RATE
            and time_base == Fraction(1, sample_rate)
            and first[0] == first[1] < 0
            and first[2] == -first[1]
            and second[0] == second[1] == 0
            and second[2] > 0
        )
        if not valid:
            raise ValueError
    except (KeyError, ValueError, ZeroDivisionError) as error:
        raise ValueError("metadados de priming incompativeis") from error
    return ReviewPriming(samples=-first[1], time_base=time_base)


def source_frame_rate(record: Mapping[str, Any]) -> float:
    """Taxa de quadros de uma fonte validada: a medida pelo FFprobe, ou 25 sem vídeo (fonte só de áudio)."""

    rate = record.get("video_frame_rate")
    return float(rate) if rate is not None else DEFAULT_FRAME_RATE


def output_frame_rate(document: Mapping[str, Any], validation: Mapping[str, Any]) -> float:
    """Taxa de quadros da saída: a da fonte do primeiro segmento, o `-r` que preview e full já aplicam.

    Exposta para o timecode (`HH:MM:SS:FF`) da interface; 25 quando a fonte não informa taxa.
    """

    first_source_id = str(document["segments"][0]["video"]["source_id"])
    record = next(item for item in validation["sources"] if str(item["id"]) == first_source_id)
    return source_frame_rate(record)


def _resolution_divisor(resolution: object) -> int:
    """Divisor das dimensões para a resolução pedida; fora da allowlist é `ARGUMENT_INVALID`."""

    divisor = RESOLUTION_DIVISORS.get(resolution) if isinstance(resolution, str) else None
    if divisor is None:
        raise _error(
            "ARGUMENT_INVALID", "A resolução informada não é suportada.", EXIT_CODES["ARGUMENT"]
        )
    return divisor


def _reduced(size: int, divisor: int) -> int:
    """Lado dividido e arredondado para baixo a par (o `yuv420p` exige par), com mínimo de 2 pixels."""

    return max(2, size // divisor // 2 * 2)


def live_canvas(validation: Mapping[str, Any], resolution: str) -> tuple[int, int]:
    """Dimensões do canvas na resolução pedida: o da full dividido e arredondado para baixo a par (mínimo 2)."""

    divisor = _resolution_divisor(resolution)
    profile = validation["profile"]
    return _reduced(int(profile["full_width"]), divisor), _reduced(int(profile["full_height"]), divisor)


def _validate_start(start_s: object, duration_s: float) -> None:
    """Recusa instantes inválidos igualmente no stream legado e na revisão."""
    if (
        isinstance(start_s, bool)
        or not isinstance(start_s, (int, float))
        or not math.isfinite(start_s)
        or start_s < 0
        or start_s > duration_s + _FRAME_EPSILON
    ):
        raise _error(
            "ARGUMENT_INVALID", "O instante informado está fora da montagem.", EXIT_CODES["ARGUMENT"]
        )


def snap_start(start_s: object, duration_s: float, frame_rate: float) -> float:
    """Cola T no quadro da saída que o contém (o quadro exibido em T), limitado ao último quadro.

    O primeiro quadro do stream tem de cair na grade `n / fps` da full para ser o mesmo quadro dela;
    `floor` escolhe o quadro que já está na tela em T, e o limite superior evita um stream vazio
    quando T é a duração. T inválido (não numérico, não finito, fora de `[0, duração]`) é recusado.
    """

    _validate_start(start_s, duration_s)
    last_frame = max(0, math.ceil(duration_s * frame_rate - _FRAME_EPSILON) - 1)
    frame = min(last_frame, math.floor(start_s * frame_rate + _FRAME_EPSILON))
    return frame / frame_rate


def _without_audio(document: Mapping[str, Any]) -> dict[str, Any]:
    """Cópia do plano com todos os segmentos mudos: o grafo do scrub só precisa do vídeo.

    Sem áudio nenhum filtro de áudio é construído e as fontes só de áudio nem são abertas. O
    vídeo do grafo não depende do áudio, então o quadro é o mesmo do stream.
    """

    return {
        **document,
        "segments": [
            {**segment, "audio": {"mode": "mute", "tracks": []}} for segment in document["segments"]
        ],
    }


def review_frame_rate(document: Mapping[str, Any], validation: Mapping[str, Any]) -> Fraction:
    """Usa a razão original da primeira fonte; ausência real mantém o fallback de 25 fps."""

    first = str(document["segments"][0]["video"]["source_id"])
    rate, invalid = validation.get("_video_frame_rates", {}).get(first, (None, False))
    record = next(item for item in validation["sources"] if str(item["id"]) == first)
    if invalid or (rate is None and record.get("video_frame_rate") is not None):
        raise _error("MEDIA_UNSUPPORTED", "A taxa de quadros da fonte é inválida.", EXIT_CODES["MEDIA"])
    return rate if rate is not None else Fraction(25, 1)


def review_frame_index(start_s: object, duration_s: float, frame_rate: Fraction) -> int:
    """Seleciona o índice comum de áudio e vídeo usando a razão original da revisão.

    A tolerância já usada pelo stream legado é aplicada em unidades de quadro, sem
    arredondar a taxa ou converter um tempo de volta a partir de um float intermediário.
    O chamador usa o índice diretamente para preparar o vídeo.
    """
    _validate_start(start_s, duration_s)
    if not isinstance(frame_rate, Fraction) or frame_rate <= 0:
        raise _error("ARGUMENT_INVALID", "A taxa de quadros da revisão é inválida.", EXIT_CODES["ARGUMENT"])
    last_frame = max(0, math.ceil(Fraction(str(duration_s)) * frame_rate) - 1)
    frame = math.floor(Fraction(str(start_s)) * frame_rate + Fraction(str(_FRAME_EPSILON)))
    return min(last_frame, frame)


def _review_video_clock(path: str) -> tuple[Fraction, Fraction]:
    """Obtém a base do stream e a origem do contêiner para converter PTS sem arredondar."""

    try:
        result = process.run_tool(
            "ffprobe",
            ["-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=time_base:format=start_time", "-of", "json", path],
            timeout_seconds=15,
        )
        if result.returncode != 0:
            raise ValueError
        payload = json.loads(result.stdout)
        raw = payload["streams"][0]["time_base"]
        if not isinstance(raw, str) or len(raw) > 64:
            raise ValueError
        base = Fraction(raw)
        start = payload["format"]["start_time"]
        if not isinstance(start, str) or len(start) > 64:
            raise ValueError
        origin = Fraction(start)
        if base <= 0:
            raise ValueError
        return base, origin
    except (process.ProcessExecutionError, ValueError, TypeError, KeyError, IndexError, ZeroDivisionError) as error:
        raise _error("MEDIA_PROBE_FAILED", "Não foi possível inspecionar o tempo da fonte.", EXIT_CODES["MEDIA"]) from error


def _ticks(seconds: Fraction, time_base: Fraction) -> int:
    """Converte segundos em ticks da base de tempo, ao tick mais próximo e com empate para longe de zero.

    É a conta do `av_rescale_q` que o FFmpeg usa para levar o `start` do `trim` (microssegundos) à base
    do stream: o filtro compara o PTS inteiro do quadro com esse tick arredondado, não com o instante exato.
    """

    exact = seconds / time_base
    return math.floor(exact + Fraction(1, 2)) if exact >= 0 else -math.floor(-exact + Fraction(1, 2))


FIRST_FRAME_PACKET_SPAN_S = 2.0
"""Quanto, a partir da posição, a sondagem por pacotes lê: o primeiro quadro está a um quadro do limiar, e o reordenamento
de B-frames (poucas dezenas de quadros no máximo) cabe com folga; sem pacote depois do limiar nesse intervalo, a sondagem
por quadros responde."""

FIRST_FRAME_CACHE_MAX = 4096
"""Entradas da memória do primeiro quadro por fonte e posição (um segmento ou camada de vídeo por entrada)."""

_FIRST_FRAME_CACHE: dict[tuple[str, int, int, str], Fraction] = {}
_FIRST_FRAME_CACHE_LOCK = threading.Lock()


def _review_first_source_pts(
    path: str, position: float, end_s: float, clock: tuple[Fraction, Fraction] | None = None,
) -> Fraction:
    """PTS do primeiro quadro do recorte (o que o `trim=start=position` do grafo mantém), sem decodificar a fonte.

    Resultado igual ao de `_first_source_pts_by_frames` (a definição, abaixo), por três camadas:
    1. Memória por identidade da fonte e posição: `(caminho, tamanho, mtime_ns, posição)`, a mesma validade do cache
       de janelas e do proxy. As janelas seguintes do mesmo segmento, a reabertura e os pontos já vistos não sondam
       de novo. Erro nunca é guardado.
    2. Pacotes (`_first_source_pts_by_packets`): o PTS do pacote é o do quadro, então basta o menor PTS de pacote a partir
       do limiar, sem decodificar. A leitura por quadros decodificava do quadro-chave anterior até a posição, o que
       custava segundos numa fonte 4K de GOP longo (4,9 s no S04E41) a cada janela fria.
    3. Quadros (`_first_source_pts_by_frames`), só quando os pacotes não respondem (sem PTS, pacote descartado ou
       corrompido, nenhum pacote depois do limiar).

    ponytail: a memória não detecta troca de fonte que preserve tamanho e `mtime_ns` (a limitação da validade por
    metadados do produto inteiro) e guarda `FIRST_FRAME_CACHE_MAX` entradas, descartando a mais antiga; ampliar ou
    persistir em disco se um episódio com milhares de segmentos reabrir com frequência.
    """

    try:
        info = os.stat(path)
        key = (str(path), info.st_size, info.st_mtime_ns, f"{float(position):.6f}")
    except OSError:
        key = None
    if key is not None:
        with _FIRST_FRAME_CACHE_LOCK:
            cached = _FIRST_FRAME_CACHE.get(key)
        if cached is not None:
            return cached
    time_base, origin = clock or _review_video_clock(path)
    value = _first_source_pts_by_packets(path, position, time_base, origin)
    if value is None:
        value = _first_source_pts_by_frames(path, position, end_s, (time_base, origin))
    if key is not None:
        with _FIRST_FRAME_CACHE_LOCK:
            if len(_FIRST_FRAME_CACHE) >= FIRST_FRAME_CACHE_MAX:
                del _FIRST_FRAME_CACHE[next(iter(_FIRST_FRAME_CACHE))]
            _FIRST_FRAME_CACHE[key] = value
    return value


def _first_source_pts_by_packets(
    path: str, position: float, time_base: Fraction, origin: Fraction,
) -> Fraction | None:
    """Primeiro quadro do recorte pelos pacotes do demuxer, sem decodificar; `None` quando eles não bastam.

    O limiar é o mesmo da sondagem por quadros (a posição em 6 casas arredondada ao tick, relativa ao início do
    contêiner). O FFprobe procura o quadro-chave anterior à posição e entrega os pacotes dali até o fim do intervalo, em
    ordem de decodificação; com B-frames o menor PTS a partir do limiar pode vir depois de um PTS maior, então o menor
    entre todos os pacotes lidos é o escolhido (a leitura vai até `FIRST_FRAME_PACKET_SPAN_S` além da posição, muito
    mais que o reordenamento). Devolve `None`, e o chamador usa a sondagem por quadros, se algum pacote vier sem PTS, se
    algum estiver descartado ou corrompido (o decoder não o entregaria como quadro), se o FFprobe falhar ou se
    nenhum pacote estiver a partir do limiar.
    """

    threshold = _ticks(Fraction(f"{float(position):.6f}"), time_base)
    origin_ticks = _ticks(origin, time_base)
    start = Fraction(str(position)) + origin - time_base
    try:
        result = process.run_tool(
            "ffprobe",
            ["-v", "error", "-select_streams", "v:0", "-read_intervals",
             f"{float(start):.12f}%{float(start + Fraction(FIRST_FRAME_PACKET_SPAN_S)):.12f}",
             "-show_packets", "-show_entries", "packet=pts,flags", "-of", "csv=p=0", path],
            timeout_seconds=15,
        )
    except process.ProcessExecutionError:
        return None
    if result.returncode != 0:
        return None
    best: int | None = None
    for line in result.stdout.splitlines():
        text, _, flags = line.strip().partition(",")
        try:
            pts = int(text)
        except ValueError:
            return None
        if "D" in flags or "C" in flags:
            return None
        if pts - origin_ticks >= threshold and (best is None or pts < best):
            best = pts
    return None if best is None else best * time_base - origin


def _first_source_pts_by_frames(
    path: str, position: float, end_s: float, clock: tuple[Fraction, Fraction] | None = None,
) -> Fraction:
    """Sonda o primeiro quadro do recorte usando PTS inteiro e saída incremental limitada (a definição).

    É a sondagem de sempre, que decodifica do quadro-chave anterior até a posição; hoje é o retorno de
    `_review_first_source_pts` quando os pacotes não bastam, e a referência com que o passo 4b provou a igualdade.

    O primeiro quadro é o primeiro que o `trim=start=position` do grafo mantém, e esse filtro não compara
    o instante exato: arredonda o início (em microssegundos, 6 casas como o plano o grava) ao tick da base
    do stream e mantém o PTS inteiro maior ou igual a ele. Um corte "no quadro" que o plano grava 0,33 us
    depois do instante do quadro (50,784067 s para o quadro 1522 de 29,97 fps, instante 50,78406667 s)
    mantém esse quadro na full; comparar o instante exato o descartaria e ancoraria o segmento no quadro
    seguinte, com o quadro mantido pelo `trim` caindo num PTS negativo e saindo da janela (149 de 150 quadros no
    S04E41). O PTS do quadro é relativo ao início do contêiner, como o do FFmpeg sem `-copyts`.
    ponytail: o `-ss` da entrada desloca os PTS por outro arredondamento ao tick, então o limiar do `trim`
    numa entrada com seek pode diferir em 1 tick do daqui, só relevante com corte alinhado ao quadro e
    frações de tick perto de 0,5 nas duas contas; a validação da janela recusa o resultado em vez de publicá-lo.
    """

    time_base, origin = clock or _review_video_clock(path)
    threshold = _ticks(Fraction(f"{float(position):.6f}"), time_base)
    origin_ticks = _ticks(origin, time_base)
    # O ffprobe só emite quadros a partir do início do intervalo, e o limiar arredondado pode ficar até meio
    # tick abaixo de `position`: o intervalo começa um tick antes para não perder esse quadro.
    absolute_start = float(Fraction(str(position)) + origin - time_base)
    absolute_end = float(Fraction(str(end_s)) + origin)
    executable = dependencies.resolve_executable("ffprobe")
    if executable is None:
        raise _error("DEPENDENCY_MISSING", "FFprobe não está disponível.", EXIT_CODES["DEPENDENCY"])
    try:
        proc = subprocess.Popen(
            [str(executable), "-v", "error", "-select_streams", "v:0", "-threads", "1",
             "-read_intervals", f"{absolute_start:.12f}%{absolute_end:.12f}", "-show_frames",
             "-show_entries", "frame=best_effort_timestamp", "-of", "csv=p=0", path],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise _error("MEDIA_PROBE_FAILED", "Não foi possível inspecionar o quadro da fonte.", EXIT_CODES["MEDIA"]) from error
    timer = threading.Timer(15, proc.kill)
    timer.start()
    try:
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline(1025)
            if not line or len(line) > 1024:
                raise ValueError("quadro nao localizado")
            try:
                pts = int(line.split(b",", 1)[0])
            except ValueError:
                continue
            if pts - origin_ticks >= threshold:
                return pts * time_base - origin
    except (OSError, ValueError) as error:
        raise _error("MEDIA_PROBE_FAILED", "Não foi possível inspecionar o quadro da fonte.", EXIT_CODES["MEDIA"]) from error
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        if proc.stdout is not None:
            proc.stdout.close()


def _review_keyframe(path: str, position: float, clock: tuple[Fraction, Fraction] | None = None) -> float:
    """Encontra o pacote chave anterior ao cursor com uma leitura limitada do FFprobe (no máximo duas).

    "Anterior" é em ticks da fonte, como o FFprobe e o `trim` do FFmpeg decidem: o `-read_intervals` leva o
    cursor ao tick mais próximo antes de procurar o pacote chave, então um cursor alguns microssegundos
    antes de um quadro-chave (o plano grava os tempos com 6 casas, e um corte "no quadro" cai fora do
    instante exato) devolve esse quadro-chave. Comparar o instante exato recusava o quadro-chave que é o
    quadro do cursor (S04E41, janelas 2848 e 2998, e qualquer janela que começa num quadro-chave com o
    ruído do ponto flutuante abaixo do instante); aqui o PTS inteiro é comparado com o tick do cursor. O
    valor devolvido pode passar do cursor em até meio tick (menos de 17 us a 30000 ticks por segundo), e o
    chamador o usa como início da decodificação, que então começa exatamente nesse quadro-chave.

    Com B-frames o seek é por DTS, que antecede o PTS do quadro-chave: um cursor entre os dois devolve um
    quadro-chave que só aparece depois dele, e os quadros do cursor ainda vêm do quadro-chave anterior. Nesse
    caso a segunda leitura procura abaixo do DTS do primeiro, que é o anterior ao cursor.
    """
    try:
        time_base, origin = clock or _review_video_clock(path)
        absolute_position = Fraction(str(position)) + origin
        limit = _ticks(absolute_position, time_base)
        seek = absolute_position
        for _ in range(2):
            result = process.run_tool("ffprobe", ["-v", "error", "-select_streams", "v:0", "-read_intervals",
                                      f"{float(seek):.12f}%+#1", "-show_packets", "-show_entries",
                                      "packet=pts,dts,flags", "-of", "json", path], timeout_seconds=15)
            if result.returncode != 0:
                raise ValueError
            packet = json.loads(result.stdout)["packets"][0]
            pts, dts = int(packet["pts"]), int(packet["dts"])
            keyframe = pts * time_base - origin
            if keyframe < 0 or "K" not in packet["flags"]:
                raise ValueError
            if pts <= limit:
                return float(keyframe)
            seek = (dts - 1) * time_base
        raise ValueError
    except (process.ProcessExecutionError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError) as error:
        raise _error("MEDIA_PROBE_FAILED", "Nao foi possivel preparar a janela da fonte.", EXIT_CODES["MEDIA"]) from error


def prepare_review_video(workdir: str | Path, document: Mapping[str, Any], validation: Mapping[str, Any],
                         first_frame: int, frame_count: int, resolution: str, *,
                         read_paths: Mapping[str, Path] | None = None) -> LiveRender:
    """Prepara vídeo na grade original; caminhos internos validados substituem fontes somente nas frações."""
    if isinstance(first_frame, bool) or not isinstance(first_frame, int) or first_frame < 0 or isinstance(frame_count, bool) or not isinstance(frame_count, int) or frame_count <= 0:
        raise _error("ARGUMENT_INVALID", "A janela de quadros informada e invalida.", EXIT_CODES["ARGUMENT"])
    root = validate_workdir(workdir)
    rate = review_frame_rate(document, validation)
    start = first_frame / rate
    duration = float(validation["timeline"]["duration_seconds"])
    if start >= duration:
        raise _error("ARGUMENT_INVALID", "O instante informado esta fora da montagem.", EXIT_CODES["ARGUMENT"])
    last_frame = min(first_frame + frame_count, math.ceil(Fraction(str(duration)) * rate))
    end = min(float(last_frame / rate), duration)
    width, height = live_canvas(validation, resolution)
    muted = _without_audio(document)
    if resolution == "full":
        read_paths = {}
    elif read_paths is None:
        read_paths, _ = _select_proxies(root, document, validation, "auto")
    first_segment = next(item for item in validation["timeline"]["segments"]
                         if float(item["end_s"]) > float(start))
    segment_start = float(first_segment["start_s"])
    segment_index = validation["timeline"]["segments"].index(first_segment)
    video = document["segments"][segment_index]["video"]
    source_id = str(video["source_id"])
    record = next(item for item in validation["sources"] if str(item["id"]) == source_id)
    source_path = str(read_paths.get(source_id, record["path"]))
    time_bases: dict[str, tuple[Fraction, Fraction]] = {source_path: _review_video_clock(source_path)}
    # O quadro da primeira vaga da janela, na grade ancorada do segmento (`build_ffmpeg_graph`): o primeiro quadro
    # da fonte (`origins`) fica no primeiro quadro da grade do segmento e os seguintes vêm um por quadro da
    # grade. O quadro-chave tem de ser anterior a ESSE quadro, e não ao `in_s + T - início` do plano, que
    # pode cair até um quadro depois dele (o início do segmento no plano não coincide com a grade): com o
    # cursor do plano, uma janela que começa um quadro antes de um quadro-chave decodificava a partir dele e
    # perdia o primeiro quadro (S04E41, janelas 2848 e 2998: 149 de 150).
    first_origin = _review_first_source_pts(source_path, float(video["in_s"]), float(video["out_s"]),
                                            time_bases[source_path])
    segment_first = math.ceil(Fraction(str(first_segment["start_s"])) * rate)
    source_cursor = first_origin + Fraction(first_frame - segment_first) / rate
    source_rate, _ = validation.get("_video_frame_rates", {}).get(source_id, (None, False))
    if source_rate is not None and source_rate != rate:
        # ponytail: com taxa de fonte diferente da grade o quadro mostrado numa vaga pode ser o anterior ao
        # instante dela em até um período da fonte, então o quadro-chave recua esse período e mais um da
        # grade; medir a fase com FFprobe e recuar só o necessário se a decodificação a mais incomodar.
        source_cursor -= 1 / source_rate + 1 / rate
    keyframe = _review_keyframe(source_path, float(max(source_cursor, Fraction(0))), time_bases[source_path])
    decode_start = max(segment_start, segment_start + keyframe - float(video["in_s"]))
    layer_origins = {}
    for index, layer in enumerate(document["layers"]):
        if layer["type"] != "video" or float(layer["end_s"]) <= float(start) or float(layer["start_s"]) >= end:
            continue
        source = str(layer["source_id"])
        source_record = next(item for item in validation["sources"] if str(item["id"]) == source)
        source_file = str(read_paths.get(source, source_record["path"]))
        if source_file not in time_bases:
            time_bases[source_file] = _review_video_clock(source_file)
        origin = _review_first_source_pts(source_file, float(layer["in_s"]), float(layer["out_s"]), time_bases[source_file])
        layer_origins[index] = origin
        layer_cursor = float(layer["in_s"]) + max(0.0, float(start) - float(layer["start_s"]))
        layer_keyframe = _review_keyframe(source_file, layer_cursor, time_bases[source_file])
        decode_start = min(decode_start, max(float(layer["start_s"]),
                           float(layer["start_s"]) + layer_keyframe - float(layer["in_s"])))
    origins = {segment_index: first_origin}
    for index, (segment, timeline) in enumerate(zip(document["segments"], validation["timeline"]["segments"], strict=True)):
        if float(timeline["end_s"]) <= decode_start or float(timeline["start_s"]) >= end or index in origins:
            continue
        source = str(segment["video"]["source_id"])
        source_record = next(item for item in validation["sources"] if str(item["id"]) == source)
        source_file = str(read_paths.get(source, source_record["path"]))
        if source_file not in time_bases:
            time_bases[source_file] = _review_video_clock(source_file)
        origins[index] = _review_first_source_pts(source_file, float(segment["video"]["in_s"]), float(segment["video"]["out_s"]), time_bases[source_file])
    graph = build_ffmpeg_graph(muted, validation, canvas_width=width, canvas_height=height,
                               windows=True, time_window=TimeWindow(decode_start, end),
                               review_window=TimeWindow(float(start), end), review_rate=rate,
                               review_frame_start=first_frame, review_frame_end=last_frame, review_origins=origins,
                               review_layer_origins=layer_origins)
    records = tuple({**record, "path": str(read_paths[record["id"]])} if record["id"] in read_paths else record
                    for record in validation["sources"])
    return LiveRender(graph, records, resolution, width, height, float(rate), float(start),
                      end - float(start), tuple(source_id for source_id in dict.fromkeys(graph.input_source_ids)
                                                if source_id in read_paths), rate, last_frame - first_frame)


REVIEW_WINDOW_KEY_VERSION = 1
"""Versão da derivação da chave de janela da revisão (`review_window_key`).

Incrementar quando uma mudança em `prepare_review_video` (a escolha do quadro-chave, a origem de cada
segmento, o que o FFprobe lê) alterar os quadros sem alterar o grafo-semente da chave: o cache persistente
atravessa versões do produto, e sem isto uma janela composta pelo código anterior seria servida como válida.
Mudança no grafo, no encoder ou no canvas já muda a chave sozinha, porque entram nela.
"""


def _file_identity(path: str | Path) -> list[Any]:
    """`[caminho, tamanho, mtime_ns]` do arquivo, a mesma validade que o cache usa para fonte e proxy."""

    try:
        info = os.stat(path)
    except OSError as error:
        raise source_unavailable() from error
    return [str(path), info.st_size, info.st_mtime_ns]


def review_window_key(workdir: str | Path, document: Mapping[str, Any], validation: Mapping[str, Any],
                      first_frame: int, frame_count: int, resolution: str) -> str:
    """Chave de conteúdo (SHA-256 em hexadecimal) da janela que `prepare_review_video` prepararia.

    É o que sustenta o cache persistente (A5, A6, A7): duas janelas com a mesma chave têm os mesmos quadros, e
    plano diferente com o mesmo trecho visível (camada fora da janela, áudio, outra sessão ou outra versão do
    plano) cai na mesma chave. A chave nasce do próprio construtor do grafo, não de uma lista paralela do que
    a janela usa: monta o grafo da janela com o plano mudo, o mesmo canvas, a mesma grade e os mesmos índices,
    com as origens e o início de decodificação como valores-semente (zero e o início da janela), porque os
    valores reais só o FFprobe conhece e são função do arquivo, que entra pela identidade. Entram também:
    a identidade (caminho, tamanho e `mtime_ns`) de cada fonte que o grafo abre e dos arquivos de fonte
    resolvidos, os argumentos do encoder, a resolução, a taxa, os índices e `REVIEW_WINDOW_KEY_VERSION`.

    A leitura do proxy NÃO entra: a janela vale igual composta do original ou do proxy válido, e uma janela
    feita antes de o proxy existir continua válida depois dele, que é o que permite reabrir sem recompor.
    Não há ffprobe nem processo aqui, só o grafo em memória, então conferir um acerto é barato.

    ponytail: os rótulos do grafo levam o índice do segmento e da camada (`textlayerN`, `vgridN`), então inserir
    ou remover camada ou segmento antes de uma janela refaz as janelas que mostram o que vem depois dele, mesmo
    sem mudar um pixel; é o lado seguro (refazer a mais, nunca servir errado), normalizar os rótulos se a edição
    de camadas no meio do episódio ficar frequente.
    """

    if (isinstance(first_frame, bool) or not isinstance(first_frame, int) or first_frame < 0
            or isinstance(frame_count, bool) or not isinstance(frame_count, int) or frame_count <= 0):
        raise _error("ARGUMENT_INVALID", "A janela de quadros informada e invalida.", EXIT_CODES["ARGUMENT"])
    validate_workdir(workdir)
    rate = review_frame_rate(document, validation)
    start = first_frame / rate
    duration = float(validation["timeline"]["duration_seconds"])
    if start >= duration:
        raise _error("ARGUMENT_INVALID", "O instante informado esta fora da montagem.", EXIT_CODES["ARGUMENT"])
    last_frame = min(first_frame + frame_count, math.ceil(Fraction(str(duration)) * rate))
    end = min(float(last_frame / rate), duration)
    width, height = live_canvas(validation, resolution)
    layer_origins = {index: Fraction(0) for index, layer in enumerate(document["layers"])
                     if layer["type"] == "video" and float(layer["end_s"]) > float(start)
                     and float(layer["start_s"]) < end}
    graph = build_ffmpeg_graph(_without_audio(document), validation, canvas_width=width, canvas_height=height,
                               windows=False, time_window=TimeWindow(float(start), end),
                               review_window=TimeWindow(float(start), end), review_rate=rate,
                               review_frame_start=first_frame, review_frame_end=last_frame,
                               review_origins={index: Fraction(0) for index in range(len(document["segments"]))},
                               review_layer_origins=layer_origins)
    records = {str(record["id"]): record for record in validation["sources"]}
    seed = LiveRender(graph, tuple(validation["sources"]), resolution, width, height, float(rate), float(start),
                      end - float(start), (), rate, last_frame - first_frame)
    material = {
        "version": REVIEW_WINDOW_KEY_VERSION,
        "resolution": resolution,
        "canvas": [width, height],
        "grid": [rate.numerator, rate.denominator],
        "first_frame": first_frame,
        "frame_count": last_frame - first_frame,
        "graph": graph.filter_complex,
        "inputs": [[source_id, _file_identity(records[source_id]["path"])]
                   for source_id in dict.fromkeys(graph.input_source_ids)],
        "fonts": sorted(_file_identity(path) for path in validation.get("_resolved_font_files", {}).values()
                        if isinstance(path, str)),
        "output": review_video_output_arguments(seed),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


REVIEW_AUDIO_KEY_VERSION = 1
"""Versão da derivação da chave do áudio contínuo (`review_audio_key`).

Incrementar quando uma mudança no encoder ou na leitura das fontes de áudio alterar o PCM ou o arquivo sem alterar o grafo-semente
da chave: o cache persistente atravessa versões do produto, e sem isto um áudio gerado pelo código anterior seria servido como
válido. Mudança no grafo, nos argumentos do encoder ou numa fonte de áudio já muda a chave sozinha, porque entram nela.
"""

_AUDIO_KEY_VIDEO_STUB = "__review_audio_key__"
"""Fonte de vídeo fictícia que o plano-esqueleto da chave usa: nenhuma trilha a lê e ela não existe nas fontes."""


def review_audio_key(workdir: str | Path, document: Mapping[str, Any], validation: Mapping[str, Any]) -> str | None:
    """Chave de conteúdo (SHA-256 em hexadecimal) do áudio contínuo do episódio inteiro, ou `None` sem áudio audível.

    É o que sustenta a persistência do áudio da revisão (phase 9, passo 8b): dois planos com a mesma chave têm o mesmo áudio,
    e um plano que só mexe no vídeo (camada, `fit`, recorte de vídeo, texto) cai na mesma chave, então editar o vídeo não
    refaz os ~45 s de áudio de um episódio. A chave nasce do próprio construtor do grafo de áudio (`build_review_audio_graph`),
    não de uma lista paralela do que o áudio usa, mas sobre um plano-esqueleto: o grafo real recorta cada fonte em janelas de
    decode planejadas com TODOS os usos dela (inclusive os de vídeo, que mudam o índice `[N:a]` das entradas sem mudar uma amostra
    do áudio, o que `tests/test_decode_windows.py` prova), então cada segmento mantém só o seu áudio e o vídeo vira um recorte fixo
    de uma fonte que nenhuma trilha lê, e as camadas somem. Entram na chave o grafo assim obtido, a identidade (caminho, tamanho e
    `mtime_ns`) de cada fonte de áudio que ele abre, os argumentos do encoder e `REVIEW_AUDIO_KEY_VERSION`.

    O áudio começa na origem (instante 0) e não depende de resolução, taxa de quadros nem do cursor: é o mesmo em toda sessão.
    Não há ffprobe nem processo aqui, só o grafo em memória, então conferir um acerto é barato.

    ponytail: os rótulos do grafo carregam o índice do segmento (`aseg{N}`, `apos{N}`), então inserir ou remover um segmento no
    começo da montagem refaz o áudio mesmo quando o PCM de trás dele não muda; é o lado seguro (refazer a mais, nunca servir
    errado), normalizar os rótulos se a edição de segmentos no começo ficar frequente.
    """

    validate_workdir(workdir)
    skeleton = {
        **document,
        "segments": [
            {"video": {"source_id": _AUDIO_KEY_VIDEO_STUB, "in_s": 0, "out_s": 1, "fit": "preserve"},
             "audio": segment["audio"]}
            for segment in document["segments"]
        ],
        "layers": [],
    }
    graph = build_review_audio_graph(skeleton, validation, 0.0)
    if graph.audio_label is None:
        return None
    records = {str(record["id"]): record for record in validation["sources"]}
    seed = LiveRender(graph, tuple(validation["sources"]), "full", 0, 0, 0.0, 0.0, 0.0, ())
    material = {
        "version": REVIEW_AUDIO_KEY_VERSION,
        "graph": graph.filter_complex,
        "inputs": [[source_id, _file_identity(records[source_id]["path"])]
                   for source_id in dict.fromkeys(graph.input_source_ids)],
        "output": review_audio_output_arguments(seed),
    }
    processing = validation["audio_processing"]
    if bool(processing.get("normalize_loudness", False)):
        # O alvo não é filtro (o grafo leva só o ganho estático, que não entra na chave): ele decide o ganho medido
        # (`render/loudness.py`), então o áudio muda com ele e a chave tem de mudar junto. Só com normalização, para a
        # chave de quem não normaliza continuar a de antes.
        material["normalize_target_lufs"] = float(processing.get("target_lufs", -16))
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("ascii")).hexdigest()


def prepare_review_audio(workdir: str | Path, document: Mapping[str, Any],
                         validation: Mapping[str, Any], start_s: float,
                         audio_gain_db: float | None = None) -> LiveRender:
    """Prepara audio continuo desde o quadro do cursor, sem construir ramos visuais.

    `audio_gain_db` é o ganho estático de normalização do plano (`render/loudness.py`), o mesmo da full; quem o tem pronto
    o passa, e a interface não serve áudio de plano que normaliza enquanto o ganho não foi medido.

    O áudio contínuo persistido (passo 8b) é este mesmo preparo com `start_s=0`: a pré-carga o codifica uma vez, desde a
    origem, com o normalizador e o limiter da full, e o servidor o entrega a partir de qualquer ponto. Com `start_s>0` é o
    fluxo antigo, de normalizador frio no cursor, que segue valendo enquanto o arquivo persistido não está pronto (P11).
    """
    validate_workdir(workdir)
    duration = float(validation["timeline"]["duration_seconds"])
    rate = review_frame_rate(document, validation)
    first_frame = review_frame_index(start_s, duration, rate)
    start = float(first_frame / rate)
    graph = build_review_audio_graph(document, validation, start, audio_gain_db)
    return LiveRender(graph=graph, source_records=tuple(validation["sources"]), resolution="full",
                      width=0, height=0, frame_rate=float(rate), start_s=start,
                      duration_s=duration - start, proxy_sources=(), frame_rate_ratio=rate)


def prepare_live(
    workdir: str | Path,
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    start_s: float,
    resolution: str,
    *,
    audio: bool = True,
    audio_gain_db: float | None = None,
) -> LiveRender:
    """Monta o grafo da montagem de T ao fim na resolução pedida, com as entradas certas.

    `full` lê sempre os originais; as frações leem o proxy válido de cada fonte de vídeo, como
    `render preview --proxy auto` (`preview._select_proxies`), e o original nas demais. `audio=False`
    (scrub) dispensa o áudio. O T é colado na grade de quadros (`snap_start`) e vira `start_s`.
    """

    width, height = live_canvas(validation, resolution)
    duration = float(validation["timeline"]["duration_seconds"])
    frame_rate = output_frame_rate(document, validation)
    start = snap_start(start_s, duration, frame_rate)
    root = validate_workdir(workdir)
    read_paths: Mapping[str, Path] = {}
    if resolution != "full":
        read_paths, _ = _select_proxies(root, document, validation, "auto")
    graph = build_ffmpeg_graph(
        document if audio else _without_audio(document),
        validation,
        canvas_width=width,
        canvas_height=height,
        windows=True,
        time_window=TimeWindow(start),
        audio_gain_db=audio_gain_db,
    )
    # Só o `-i` troca: grafo, canvas e taxa seguem os metadados do original validado.
    records = tuple(
        {**record, "path": str(read_paths[record["id"]])} if record["id"] in read_paths else record
        for record in validation["sources"]
    )
    return LiveRender(
        graph=graph,
        source_records=records,
        resolution=resolution,
        width=width,
        height=height,
        frame_rate=frame_rate,
        start_s=start,
        duration_s=round(duration - start, 6),
        proxy_sources=tuple(
            source_id for source_id in dict.fromkeys(graph.input_source_ids) if source_id in read_paths
        ),
    )


def live_arguments(
    live: LiveRender, filter_script: Path, output_arguments: Sequence[str], *, accel: str = "cpu"
) -> list[str]:
    """Comando do FFmpeg (sem o executável): entradas do render, filtro por arquivo e a saída dada.

    As entradas (`-ss`/`-t` das janelas de decode, imagens estáticas, caminhos do original ou do proxy)
    vêm da mesma `preview._build_ffmpeg_arguments` da preview e da full, cortadas antes do filtro.
    A saída é de quem chama: `stream_output_arguments`, `frame_output_arguments` ou, na prova, um
    `framemd5` no lugar do encoder.

    `accel` só escolhe a leitura: `cpu` (padrão, o stream e o quadro de scrub legados nunca a mudam, UI-01) ou
    `gpu`, que põe `-hwaccel cuda` (NVDEC) em cada entrada de vídeo quando há no máximo `GPU_MAX_VIDEO_INPUTS`
    delas, como a preview e a full fazem com `--accel gpu`. O encoder é sempre o da saída dada: os quadros
    decodificados pelo NVDEC são iguais aos da CPU (`tests/test_review_render.py`), então a janela da revisão
    pode escolher o modo sem mudar a chave de conteúdo do cache. Quem pede `gpu` decide o retorno à CPU.
    """

    full_command = _build_ffmpeg_arguments(
        live.graph,
        live.source_records,
        Path("saida.mp4"),
        filter_script=filter_script,
        duration_seconds=live.duration_s,
        frame_rate=live.frame_rate,
        accel=accel,
    )
    filter_option = dependencies.ffmpeg_filter_option()
    inputs = full_command[: full_command.index(filter_option)]
    return [*inputs, filter_option, str(filter_script), *output_arguments]


@functools.lru_cache(maxsize=512)
def _is_not_8_bit(path: str, size: int, mtime_ns: int) -> bool:
    """O primeiro vídeo da fonte NÃO é `yuv420p` de 8 bits (ou o FFprobe não respondeu: o seguro é tratar como 10 bits).

    Chaveado por `(caminho, tamanho, mtime_ns)`: fonte alterada refaz a sondagem, e a mesma fonte é sondada uma
    única vez por processo (uma chamada de FFprobe, só no caso raro de `review_decode_accel` abaixo).
    """

    try:
        result = process.run_tool(
            "ffprobe",
            ["-v", "error", "-select_streams", "v:0", "-show_entries", "stream=pix_fmt", "-of", "json", path],
            timeout_seconds=15,
        )
        if result.returncode != 0:
            return True
        return json.loads(result.stdout)["streams"][0]["pix_fmt"] != "yuv420p"
    except (process.ProcessExecutionError, ValueError, TypeError, KeyError, IndexError):
        return True


def review_decode_accel(render: LiveRender, *, gpu: bool) -> str:
    """Modo de leitura (`cpu` ou `gpu`) da janela da revisão: NVDEC só onde ele prova entregar os quadros da CPU.

    Decisão do líder da phase 9 (passo 4, opção A). O decode do NVDEC é bit a bit o da CPU, mas um HEVC de 10 bits
    chega como `p010le` e a conversão `p010le` para `yuv420p` do swscale arredonda o plano V de outro jeito que a de
    `yuv420p10le` para `yuv420p` (Y e U idênticos, PSNR do V perto de 50 dB). A diferença só aparece quando o grafo
    NÃO tem escala (canvas do tamanho da fonte, que na revisão é a resolução `full` de uma fonte do tamanho do canvas):
    com escala, que é o caso das frações 1/2, 1/3 e 1/4, os quadros são idênticos (`tests/test_review_render.py`,
    `ReviewNvdecEquivalenceTests`). A janela é um derivado compartilhado por chave de conteúdo que não inclui o modo de
    leitura, então ela não pode mudar um pixel conforme a máquina tenha GPU ou não. Resultado:
    - sem GPU, ou lendo só proxies (H.264 de 720p, que a CPU decodifica sem custo e o NVDEC só atrasaria): `cpu`;
    - H.264 e HEVC de 8 bits, em qualquer resolução, e HEVC de 10 bits nas frações: `gpu`;
    - HEVC de 10 bits original em `full`: `cpu`;
    - H.264 de 10 bits (High 10), em qualquer resolução: `cpu`. A allowlist de fontes aceita H.264 em qualquer formato de
      pixel, e a regra é o NVDEC só onde a igualdade está provada: não há prova para ele (um experimento isolado não viu
      diferença em `full` e em `1/2`, o que não cobre outras resoluções nem outro driver), então vale o caminho sem risco.
      Um codec fora de `h264` e `hevc` também fica na CPU.

    `gpu` é um pedido: `live_arguments` ainda o recusa acima de `GPU_MAX_VIDEO_INPUTS` entradas de vídeo, e quem o
    pede volta à CPU se o FFmpeg falhar.

    ponytail: o `full` com fonte HEVC de 10 bits e todo H.264 de 10 bits leem pela CPU, e a alternativa que os poria na
    GPU é inserir `format=yuv420p10le` logo depois do decode das entradas de 10 bits no grafo (igualou nos testes isolados
    com HEVC, com e sem escala), o que mexe em `ffmpeg_graph.py`, mais a prova de igualdade do H.264 de 10 bits; fazer isso
    se a revisão dessas fontes precisar de NVDEC.
    """

    if not gpu:
        return "cpu"
    records = {str(record["id"]): record for record in render.source_records}
    originals = [records[source_id] for source_id in dict.fromkeys(render.graph.input_source_ids)
                 if records[source_id].get("kind") == "video" and source_id not in render.proxy_sources]
    if not originals:
        return "cpu"
    for record in originals:
        codec = record.get("video_codec")
        if codec not in ("h264", "hevc"):
            return "cpu"
        if codec == "hevc" and render.resolution != "full":
            continue  # HEVC de 10 bits em fração é igual à CPU (com escala); só o `full` sem escala diverge
        try:
            info = os.stat(record["path"])
        except OSError:
            return "cpu"
        if _is_not_8_bit(str(record["path"]), info.st_size, info.st_mtime_ns):
            return "cpu"
    return "gpu"


def _transmission_video_arguments(frame_rate: float) -> list[str]:
    """Codec de vídeo do encoder de transmissão, com o quadro-chave a cada meio segundo na taxa dada.

    Fonte única para o stream da montagem e o da fonte inteira: os dois entregam o mesmo formato ao `<video>`.
    """

    keyframe_interval = max(1, round(frame_rate * LIVE_KEYFRAME_INTERVAL_S))
    return [
        "-c:v", LIVE_VIDEO_ENCODER, "-preset", LIVE_VIDEO_PRESET, "-tune", LIVE_VIDEO_TUNE,
        "-crf", str(LIVE_VIDEO_CRF), "-g", str(keyframe_interval), "-pix_fmt", "yuv420p",
    ]


def _transmission_audio_arguments() -> list[str]:
    """Codec de áudio do encoder de transmissão (AAC 48 kHz), comum ao stream da montagem e ao da fonte."""

    return ["-c:a", "aac", "-b:a", LIVE_AUDIO_BITRATE, "-ar", str(LIVE_AUDIO_SAMPLE_RATE)]



def review_video_output_arguments(render: LiveRender) -> list[str]:
    """Codifica apenas video com taxa racional e numero de quadros da janela."""
    if render.frame_rate_ratio is None or render.frame_count is None:
        raise ValueError("janela de video de revisao invalida")
    return ["-map", f"[{render.graph.video_label}]", "-map_metadata", "-1",
            *_transmission_video_arguments(render.frame_rate), "-r", str(render.frame_rate_ratio),
            "-frames:v", str(render.frame_count), "-an", "-movflags", LIVE_MOVFLAGS, "-f", "mp4", "pipe:1"]


def review_audio_output_arguments(render: LiveRender) -> list[str]:
    """Uma codificação: fMP4 no stdout e metadados framecrc no stderr.

    O chamador lê stderr em um único consumidor e continua drenando após o priming;
    sem isso o tee bloqueia. Cada pacote fecha um fragmento porque `frag_keyframe`
    não publica dados de uma trilha apenas de áudio antes do fim. A saída não existe
    para uma timeline muda.
    """
    if render.graph.audio_label is None:
        raise ValueError("a montagem nao possui audio audivel")
    tee = "[f=mp4:movflags=+frag_every_frame+empty_moov+default_base_moof]pipe:1|[f=framecrc]pipe:2"
    return ["-map", f"[{render.graph.audio_label}]", *_transmission_audio_arguments(), "-f", "tee", tee]


def stream_output_arguments(live: LiveRender) -> list[str]:
    """Saída do stream: MP4 fragmentado H.264/AAC no stdout, com o encoder de transmissão.

    A taxa de saída é a da full (`-r`), o áudio é o mesmo AAC 48 kHz, e `-t` fecha o fim da montagem.
    Sem grupo de áudio de T ao fim o stream sai sem áudio (`-an`).
    """

    arguments = [
        "-map", f"[{live.graph.video_label}]", "-map_metadata", "-1",
        *_transmission_video_arguments(live.frame_rate),
        "-r", _number(live.frame_rate),
    ]
    if live.graph.audio_label:
        arguments.extend(["-map", f"[{live.graph.audio_label}]", *_transmission_audio_arguments()])
    else:
        arguments.append("-an")
    arguments.extend(["-movflags", LIVE_MOVFLAGS, "-t", _number(live.duration_s), "-f", "mp4", "pipe:1"])
    return arguments


def frame_output_arguments(live: LiveRender) -> list[str]:
    """Saída do scrub: o primeiro quadro do grafo como JPEG no stdout, sem áudio."""

    return [
        "-map", f"[{live.graph.video_label}]", "-frames:v", "1", "-an",
        "-c:v", "mjpeg", "-q:v", str(SCRUB_JPEG_QUALITY), "-pix_fmt", "yuvj420p",
        "-f", "image2pipe", "pipe:1",
    ]


def stream_arguments(live: LiveRender, filter_script: Path) -> list[str]:
    """Argumentos completos do stream da montagem de `live.start_s` ao fim (função 1 da T1)."""

    return live_arguments(live, filter_script, stream_output_arguments(live))


@contextmanager
def filter_script(workdir: str | Path, live: LiveRender) -> Iterator[Path]:
    """Grava o grafo em arquivo UTF-8 de `.tmp` (transporte do filtro) e o remove ao sair, em qualquer desfecho."""

    # O layout só dá o `.tmp` da raiz ao arquivo do filtro; a revisão ao vivo é sempre do plano da raiz.
    plan = resolve_plan(workdir)
    temporary = plan.root / ".tmp"
    _ensure_directory(temporary)
    layout = PreviewLayout(root=plan.root, temporary=temporary, destination=plan.preview)
    script = _create_filter_script(layout, live.graph, "live")
    try:
        yield script
    finally:
        _cleanup_filter_script(script)


def extract_frame(
    workdir: str | Path,
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    start_s: float,
    resolution: str,
) -> bytes:
    """Extrai o quadro composto de `start_s` (função 2 da T1), como JPEG, pelo mesmo grafo do stream.

    Serve ao scrub: é o primeiro quadro do grafo de T ao fim, idêntico ao primeiro quadro do stream
    antes de qualquer encoder com perda. Falha com `FRAME_FAILED`, sem stderr nem caminho na mensagem.
    """

    failure = _error("FRAME_FAILED", "Não foi possível extrair este quadro.", EXIT_CODES["OPERATION"])
    executable = dependencies.resolve_executable("ffmpeg")
    if executable is None:
        raise _error(
            "DEPENDENCY_MISSING", "FFmpeg não está disponível localmente.", EXIT_CODES["DEPENDENCY"]
        )
    live = prepare_live(workdir, document, validation, start_s, resolution, audio=False)
    with filter_script(workdir, live) as script:
        arguments = live_arguments(live, script, frame_output_arguments(live))
        try:
            result = subprocess.run(
                [str(executable), *arguments],
                capture_output=True,
                check=False,
                shell=False,
                timeout=SCRUB_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise failure from error
    if result.returncode != 0 or not result.stdout.startswith(b"\xff\xd8"):
        raise failure
    return result.stdout


# --- Fonte inteira (phase 7, T5) ------------------------------------------------------------------


def source_unavailable() -> CliError:
    """Erro público de fonte do plano que sumiu ou deixou de ser arquivo regular, sem caminho na mensagem.

    `exit_code` de mídia, como o `SOURCE_INVALID` do restante do produto (a interface o mostra como 409).
    """

    return _error("SOURCE_INVALID", "Não foi possível ler uma fonte do plano.", EXIT_CODES["MEDIA"])


@dataclass(frozen=True)
class SourceLive:
    """Uma fonte inteira pronta para virar comando: arquivo lido (original ou proxy), canvas e instante.

    `start_s` é o primeiro quadro do stream, colado na grade de quadros da própria fonte, e `seek_s` o
    `-ss` que o alcança (`SOURCE_SEEK_SLACK_S` antes). `width` e `height` são `None` na fonte só de
    áudio, que o stream entrega sem imagem. `proxy` indica que o arquivo lido é o proxy da fonte.
    """

    source_id: str
    kind: str
    read_path: Path
    resolution: str
    width: int | None
    height: int | None
    frame_rate: float
    start_s: float
    seek_s: float
    proxy: bool

    @property
    def has_video(self) -> bool:
        """Se o stream tem imagem: só a fonte de vídeo, e só ela tem canvas."""

        return self.width is not None


def source_record(validation: Mapping[str, Any], source_id: object) -> Mapping[str, Any]:
    """Registro validado da fonte de vídeo ou áudio com esse id; qualquer outro valor é `ARGUMENT_INVALID`.

    Imagem estática não entra no modo Fonte. A mensagem é fixa e não ecoa o id recebido.
    """

    for record in validation["sources"]:
        if str(record["id"]) == source_id and record["kind"] in SOURCE_VIEW_KINDS:
            return record
    raise _error("ARGUMENT_INVALID", "A fonte informada não está no plano.", EXIT_CODES["ARGUMENT"])


def source_canvas(record: Mapping[str, Any], resolution: str) -> tuple[int, int]:
    """Dimensões da imagem do stream da fonte: as dela, reduzidas a `SOURCE_MAX_SIDE`, divididas e pares.

    Mantém a proporção da fonte (nada é cortado nem ganha barras) e vale igual com o original ou o proxy
    (o proxy cabe em 1280x720 e é ampliado quando a fração pede mais, sem mudar o tamanho do stream).
    ponytail: a rotação gravada no metadado da fonte (celular na vertical) não é lida, o produto inteiro
    parte das dimensões codificadas, tratar a rotação em `media.py` quando uma fonte real chegar rodada.
    """

    divisor = _resolution_divisor(resolution)
    width, height = int(record["video_width"]), int(record["video_height"])
    longest = max(width, height)
    if longest > SOURCE_MAX_SIDE:
        width, height = width * SOURCE_MAX_SIDE // longest, height * SOURCE_MAX_SIDE // longest
    return _reduced(width, divisor), _reduced(height, divisor)


def prepare_source_live(
    workdir: str | Path,
    validation: Mapping[str, Any],
    source_id: str,
    start_s: float,
    resolution: str,
) -> SourceLive:
    """Monta a leitura da fonte inteira a partir de T na resolução pedida.

    `full` lê sempre o original; as frações de uma fonte de vídeo leem o proxy válido (`lookup_proxy`, só
    por metadados) e o original quando ele não existe ou está obsoleto, como `render preview --proxy auto`.
    Fonte que sumiu depois da validação é `SOURCE_INVALID`. T é colado na grade de quadros da fonte
    (`snap_start`) e T fora de `[0, duração]` é `ARGUMENT_INVALID`.
    """

    record = source_record(validation, source_id)
    has_video = record["kind"] == "video"
    # A resolução é validada mesmo na fonte só de áudio, que a ignora: o pedido é o mesmo nos dois casos.
    _resolution_divisor(resolution)
    width, height = source_canvas(record, resolution) if has_video else (None, None)
    frame_rate = source_frame_rate(record)
    start = snap_start(start_s, float(record["duration_seconds"]), frame_rate)
    root = validate_workdir(workdir)
    path = Path(str(record["path"]))
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise source_unavailable()
    except OSError as error:
        raise source_unavailable() from error
    proxy = False
    if has_video and resolution != "full":
        status = lookup_proxy(root, str(record["id"]), path)
        if status.state == "valid":
            path, proxy = status.path, True
    return SourceLive(
        source_id=str(record["id"]),
        kind=str(record["kind"]),
        read_path=path,
        resolution=resolution,
        width=width,
        height=height,
        frame_rate=frame_rate,
        start_s=start,
        seek_s=max(0.0, round(start - SOURCE_SEEK_SLACK_S, 6)) if start > 0 else 0.0,
        proxy=proxy,
    )


def _source_input_arguments(live: SourceLive) -> list[str]:
    """Entrada única da fonte: `-ss` de entrada (seek preciso) só quando T não é o início, e o arquivo lido."""

    arguments = ["-hide_banner", "-nostdin", "-loglevel", "error"]
    if live.seek_s > 0:
        arguments.extend(["-ss", _number(live.seek_s)])
    return [*arguments, "-i", str(live.read_path)]


def _source_scale(live: SourceLive) -> str:
    """Filtro de imagem do stream: o canvas da fonte e pixel quadrado, como todo ramo da montagem."""

    return f"scale={live.width}:{live.height},setsar=1"


def source_stream_arguments(live: SourceLive) -> list[str]:
    """Comando do FFmpeg (sem o executável) que transmite a fonte de `live.start_s` ao fim, em MP4 fragmentado.

    Mesmo encoder de transmissão da montagem. A fonte de vídeo leva `0:a:0?` (áudio opcional: o vídeo
    sem som segue sem faixa); a de áudio sai só com AAC, e o `<video>` a toca sem imagem. O áudio vai
    sempre a estéreo, o que o navegador aceita de qualquer layout de origem.
    """

    arguments = _source_input_arguments(live)
    if live.has_video:
        arguments.extend(
            ["-map", "0:v:0", "-vf", _source_scale(live), *_transmission_video_arguments(live.frame_rate)]
        )
        audio_map = "0:a:0?"
    else:
        audio_map = "0:a:0"
    arguments.extend(
        [
            "-map", audio_map, *_transmission_audio_arguments(), "-ac", "2",
            "-map_metadata", "-1", "-movflags", LIVE_MOVFLAGS, "-f", "mp4", "pipe:1",
        ]
    )
    return arguments


def source_frame_arguments(live: SourceLive) -> list[str]:
    """Comando do FFmpeg do quadro de scrub da fonte em `live.start_s`, como JPEG no stdout (só fonte de vídeo)."""

    if not live.has_video:
        raise _error("ARGUMENT_INVALID", "Esta fonte não tem imagem.", EXIT_CODES["ARGUMENT"])
    return [
        *_source_input_arguments(live),
        "-map", "0:v:0", "-vf", _source_scale(live), "-frames:v", "1", "-an",
        "-c:v", "mjpeg", "-q:v", str(SCRUB_JPEG_QUALITY), "-pix_fmt", "yuvj420p",
        "-f", "image2pipe", "pipe:1",
    ]
