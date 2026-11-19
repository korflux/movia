"""Candidatos de corte e trechos a manter a partir da transcrição publicada (`editor cuts suggest`).

Responsabilidade: dar ao agente, em tempos da fonte, (1) os trechos a manter que a regra de pausas do
perfil vlog produz (`keep`, prontos para virar `segments` do plano) e (2) os candidatos a corte
(`candidates`: pausas, vícios, repetições e trechos curtos descartados), cada um com as palavras das
bordas e o motivo. É a fonte única da regra de cortes: nenhum outro módulo repete pausa, folga, teto,
descarte ou grade.

O módulo é somente leitura: lê a transcrição (`analysis/transcript.py`), inspeciona a fonte por
FFprobe (`media.inspect_source`) para conferir que a transcrição é dela e para obter a taxa de quadros,
e responde só no envelope; não grava arquivo, não altera plano, não usa rede. Vícios, repetições e
hesitações são sempre candidatos: só pausas viram `keep`, e nenhuma fala é cortada sozinha.

Fluxo: validar argumentos (antes de tocar no trabalho) -> validar o trabalho -> ler a transcrição ->
conferir a fonte (`ANALYSIS_STALE`) -> filtrar a janela -> agrupar por pausa -> folgas, teto e grade ->
descartar curtos e unir -> candidatos -> responder.

Pontos de extensão: as constantes `CUTS_*` são a fonte única de padrões e faixas; `capabilities` e a
CLI as leem daqui.
"""

from __future__ import annotations

import math
import os
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .. import media
from ..contracts import EXIT_CODES, CliError
from ..workdir import validate_source_id, validate_workdir
from .captions import parse_decimal, parse_window
from .transcript import Word, invalid_error, read_transcription


# --- Constantes do contrato (fonte única) -----------------------------------------------------------

# Padrões do perfil vlog (youtube-editing.md, regra de pausas) e faixas fechadas (decisão 8 da spec).
CUTS_MIN_PAUSE_DEFAULT_S = 0.5
CUTS_MIN_PAUSE_RANGE_S = (0.1, 10.0)
CUTS_PAD_BEFORE_DEFAULT_S = 0.05
CUTS_PAD_BEFORE_RANGE_S = (0.0, 1.0)
CUTS_PAD_AFTER_DEFAULT_S = 0.23
CUTS_PAD_AFTER_RANGE_S = (0.0, 1.0)
CUTS_MAX_PAUSE_KEEP_DEFAULT_S = 3.0
CUTS_MAX_PAUSE_KEEP_RANGE_S = (1.0, 30.0)
CUTS_MIN_KEEP_DEFAULT_S = 0.6
CUTS_MIN_KEEP_RANGE_S = (0.0, 5.0)

# Vícios de fala em português, lista fechada comparada no texto normalizado (decisão 10 da spec; medida
# em 34.003 palavras de 9 trabalhos do canal). `é` fica fora: só conta com pausa ao lado, ver `_is_filler`.
CUTS_FILLERS_PT = frozenset(
    {"né", "tipo", "então", "assim", "aí", "ai", "tá", "sei", "ah", "ahn", "hum", "hmm", "uhum"}
)
# Palavra ambígua: é vício só quando isolada por pausa (`min_pause_s`) antes ou depois.
_FILLER_NEEDS_PAUSE = "é"
# Único idioma em que a lista de vícios vale; em outro a saída traz `fillers_checked` falso.
_FILLERS_LANGUAGE = "pt"

# Casas decimais do artefato publicado e da resposta: comparar e emitir nesta precisão evita que
# `3.3 - 2.7 = 0.5999999999999996` esconda uma pausa de exatamente 0,5 s.
_TIME_DECIMALS = 6
# Tolerância da grade em quadros, como no script de referência: `0.9999999 quadro` conta como inteiro.
_GRID_EPSILON = Fraction(1, 10**6)


@dataclass(frozen=True)
class _Params:
    """Parâmetros da regra de pausas já convertidos (decisão 8 da spec)."""

    min_pause_s: float
    pad_before_s: float
    pad_after_s: float
    max_pause_keep_s: float
    min_keep_s: float


def _parse_params(
    min_pause_s: str | None,
    pad_before_s: str | None,
    pad_after_s: str | None,
    max_pause_keep_s: str | None,
    min_keep_s: str | None,
) -> _Params:
    """Valida os parâmetros opcionais da regra de pausas, com o padrão do perfil vlog quando ausentes."""

    def number(raw: str | None, flag: str, default: float, bounds: tuple[float, float]) -> float:
        """Decimal sem sinal dentro da faixa fechada; a mensagem nomeia a regra e nunca o valor recebido."""

        if raw is None:
            return default
        value = parse_decimal(raw)
        if value is not None and bounds[0] <= value <= bounds[1]:
            return value
        raise CliError(
            code="ARGUMENT_INVALID",
            message=f"O argumento {flag} deve ser um número de {bounds[0]:g} a {bounds[1]:g} segundos.",
            exit_code=EXIT_CODES["ARGUMENT"],
        )

    return _Params(
        min_pause_s=number(min_pause_s, "--min-pause-s", CUTS_MIN_PAUSE_DEFAULT_S, CUTS_MIN_PAUSE_RANGE_S),
        pad_before_s=number(pad_before_s, "--pad-before-s", CUTS_PAD_BEFORE_DEFAULT_S, CUTS_PAD_BEFORE_RANGE_S),
        pad_after_s=number(pad_after_s, "--pad-after-s", CUTS_PAD_AFTER_DEFAULT_S, CUTS_PAD_AFTER_RANGE_S),
        max_pause_keep_s=number(
            max_pause_keep_s, "--max-pause-keep-s", CUTS_MAX_PAUSE_KEEP_DEFAULT_S, CUTS_MAX_PAUSE_KEEP_RANGE_S
        ),
        min_keep_s=number(min_keep_s, "--min-keep-s", CUTS_MIN_KEEP_DEFAULT_S, CUTS_MIN_KEEP_RANGE_S),
    )


# --- Conferência da fonte ---------------------------------------------------------------------------


def _stale_error() -> CliError:
    """Transcrição que não é da fonte atual (fonte ausente, de outro tamanho ou de outra duração)."""

    return CliError(
        code="ANALYSIS_STALE",
        message="A transcrição não corresponde à fonte atual; analise e transcreva a fonte de novo.",
        exit_code=EXIT_CODES["STATE"],
    )


def _inspect_current_source(path: str, size_bytes: int, duration_seconds: float) -> media.MediaMetadata:
    """Inspeciona a fonte registrada na transcrição e prova que é a mesma (tamanho e duração em 6 casas).

    A prova é por `size_bytes` e `duration_seconds`, sem recalcular SHA-256 (decisão 12): barata e
    suficiente para pegar fonte trocada ou regravada. Fonte ausente é `ANALYSIS_STALE`, conferida antes
    do FFprobe porque `inspect_source` trata caminho inexistente como mídia ilegível (`SOURCE_INVALID`).
    """

    if not os.path.lexists(path):
        raise _stale_error()
    metadata = media.inspect_source(path, require_audio=False)
    if (
        metadata.size_bytes != size_bytes
        or metadata.duration_seconds is None
        or round(metadata.duration_seconds, _TIME_DECIMALS) != round(duration_seconds, _TIME_DECIMALS)
    ):
        raise _stale_error()
    return metadata


# --- Grade de quadros -----------------------------------------------------------------------------------


class _Grid:
    """Alinha tempos à grade de quadros da fonte; sem taxa (só áudio) devolve o tempo bruto em 6 casas."""

    def __init__(self, frame_rate: Fraction | None) -> None:
        self._rate = frame_rate

    def down(self, seconds: float) -> float:
        """Maior quadro inteiro menor ou igual ao tempo, nunca negativo."""

        seconds = max(seconds, 0.0)
        if self._rate is None:
            return round(seconds, _TIME_DECIMALS)
        frames = math.floor(Fraction(seconds) * self._rate + _GRID_EPSILON)
        return round(float(Fraction(frames) / self._rate), _TIME_DECIMALS)

    def up(self, seconds: float) -> float:
        """Menor quadro inteiro maior ou igual ao tempo."""

        if self._rate is None:
            return round(seconds, _TIME_DECIMALS)
        frames = math.ceil(Fraction(seconds) * self._rate - _GRID_EPSILON)
        return round(float(Fraction(frames) / self._rate), _TIME_DECIMALS)


# --- Regra das pausas ------------------------------------------------------------------------------------


def _text(word: Word) -> str:
    """Texto da palavra sem o espaço inicial do Whisper."""

    return word.text.strip()


def _normalize(word: Word) -> str:
    """Texto comparável da palavra: NFC, minúsculas e sem pontuação nas pontas (`Eu,` vira `eu`)."""

    text = unicodedata.normalize("NFC", word.text).lower()
    start, end = 0, len(text)
    while start < end and not text[start].isalnum():
        start += 1
    while end > start and not text[end - 1].isalnum():
        end -= 1
    return text[start:end]


def _group_by_pause(words: list[Word], min_pause_s: float) -> list[list[Word]]:
    """Agrupa palavras consecutivas; uma pausa maior ou igual a `min_pause_s` fecha o grupo."""

    groups: list[list[Word]] = [[words[0]]]
    for previous, current in zip(words, words[1:]):
        if round(current.start_s - previous.end_s, _TIME_DECIMALS) >= min_pause_s:
            groups.append([current])
        else:
            groups[-1].append(current)
    return groups


def _group_interval(
    group: list[Word],
    following: Word | None,
    params: _Params,
    grid: _Grid,
    duration_s: float,
) -> tuple[float, float]:
    """Intervalo do grupo com folgas, teto de pausa, limites da fonte e grade de quadros.

    O teto olha a pausa real até a próxima palavra da transcrição (`following`), mesmo fora da janela:
    se ela passa de `max_pause_keep_s`, o trecho termina exatamente isso depois da última palavra, no
    lugar de `pad_after_s`. Início desce e fim sobe na grade, e o fim nunca passa do último quadro inteiro.
    """

    gap = 0.0 if following is None else round(following.start_s - group[-1].end_s, _TIME_DECIMALS)
    tail = params.max_pause_keep_s if gap > params.max_pause_keep_s else params.pad_after_s
    start = grid.down(group[0].start_s - params.pad_before_s)
    end = min(grid.up(min(group[-1].end_s + tail, duration_s)), grid.down(duration_s))
    return start, end


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Une trechos que se tocam ou se sobrepõem, em ordem de início."""

    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _is_filler(index: int, window: list[Word], min_pause_s: float) -> bool:
    """Diz se `window[index]` é vício: da lista fechada, ou `é` com pausa maior ou igual a `min_pause_s` ao lado."""

    text = _normalize(window[index])
    if text in CUTS_FILLERS_PT:
        return True
    if text != _FILLER_NEEDS_PAUSE:
        return False
    word = window[index]
    before = index > 0 and round(word.start_s - window[index - 1].end_s, _TIME_DECIMALS) >= min_pause_s
    after = index + 1 < len(window) and round(window[index + 1].start_s - word.end_s, _TIME_DECIMALS) >= min_pause_s
    return before or after


def _speech_candidates(window: list[Word], min_pause_s: float, check_fillers: bool) -> list[dict[str, Any]]:
    """Candidatos de vício e de repetição da janela; nunca viram `keep`, só informam o agente.

    `word_before` é a palavra imediatamente antes do trecho e `word_after` a que começa em `out_s` ou
    depois (a ocorrência mantida, na repetição); ambos são `None` na borda da janela.
    """

    found: list[dict[str, Any]] = []

    def neighbor(index: int) -> str | None:
        return _text(window[index]) if 0 <= index < len(window) else None

    if check_fillers:
        for index, word in enumerate(window):
            if _is_filler(index, window, min_pause_s):
                found.append(
                    {
                        "type": "filler",
                        "in_s": round(word.start_s, _TIME_DECIMALS),
                        "out_s": round(word.end_s, _TIME_DECIMALS),
                        "word_before": neighbor(index - 1),
                        "word_after": neighbor(index + 1),
                        "reason": "Vício de fala da lista fechada do português.",
                    }
                )
    index = 0
    while index < len(window):
        last = index
        while last + 1 < len(window) and _normalize(window[last + 1]) == _normalize(window[index]) != "":
            last += 1
        if last > index:
            found.append(
                {
                    "type": "repeat",
                    "in_s": round(window[index].start_s, _TIME_DECIMALS),
                    "out_s": round(window[last].start_s, _TIME_DECIMALS),
                    "word_before": neighbor(index - 1),
                    "word_after": neighbor(last),
                    "reason": "Mesma palavra repetida em seguida; a última ocorrência é a mantida.",
                }
            )
        index = last + 1
    return found


# --- Ponto de entrada ------------------------------------------------------------------------------------


def suggest_cuts(
    workdir: str | Path,
    source_id: str,
    *,
    start_s: str | None = None,
    end_s: str | None = None,
    min_pause_s: str | None = None,
    pad_before_s: str | None = None,
    pad_after_s: str | None = None,
    max_pause_keep_s: str | None = None,
    min_keep_s: str | None = None,
) -> dict[str, Any]:
    """Sugere trechos a manter e candidatos a corte da fala da fonte, sem escrever nada no trabalho.

    Pertencimento à janela: uma palavra entra quando seu INÍCIO está em `[start_s, end_s)`, igual a
    `captions suggest`. Os grupos usam só as palavras da janela; a pausa que decide o teto é a real.

    `ponytail: só pausas viram keep; vícios e repetições ficam como candidatos para o agente decidir, definir corte assistido se houver demanda`;
    `ponytail: a taxa da grade é a da primeira trilha de vídeo, fonte de taxa variável usa a média informada pelo FFprobe, tratar VFR se aparecer fonte assim`.
    """

    safe_source_id = validate_source_id(source_id)
    window_start, window_end = parse_window(start_s, end_s)
    params = _parse_params(min_pause_s, pad_before_s, pad_after_s, max_pause_keep_s, min_keep_s)

    root = validate_workdir(workdir)
    transcription = read_transcription(root, safe_source_id)
    if transcription.source_path is None or transcription.source_size_bytes is None:
        raise invalid_error()
    metadata = _inspect_current_source(
        transcription.source_path, transcription.source_size_bytes, transcription.source_duration_seconds
    )
    frame_rate = metadata.video_frame_rate_ratio
    if metadata.video_codec is not None and frame_rate is None:
        raise CliError(
            code="SOURCE_INVALID",
            message="A taxa de quadros da fonte não pôde ser lida.",
            exit_code=EXIT_CODES["MEDIA"],
        )
    grid = _Grid(frame_rate)
    duration_s = transcription.source_duration_seconds

    spoken = [word for word in transcription.words if _text(word)]
    window = [
        word
        for word in spoken
        if word.start_s >= window_start and (window_end is None or word.start_s < window_end)
    ]
    keep: list[tuple[float, float]] = []
    candidates: list[dict[str, Any]] = []
    if window:
        position = {id(word): index for index, word in enumerate(spoken)}
        for group in _group_by_pause(window, params.min_pause_s):
            next_index = position[id(group[-1])] + 1
            following = spoken[next_index] if next_index < len(spoken) else None
            start, end = _group_interval(group, following, params, grid, duration_s)
            if end > start and round(end - start, _TIME_DECIMALS) >= params.min_keep_s:
                keep.append((start, end))
            else:
                candidates.append(
                    {
                        "type": "short_keep",
                        "in_s": start,
                        "out_s": max(start, end),
                        "words": [_text(word) for word in group],
                        "reason": "Trecho de fala mais curto que --min-keep-s, fora dos trechos a manter.",
                    }
                )
        for previous, current in zip(window, window[1:]):
            if round(current.start_s - previous.end_s, _TIME_DECIMALS) >= params.min_pause_s:
                candidates.append(
                    {
                        "type": "pause",
                        "in_s": round(previous.end_s, _TIME_DECIMALS),
                        "out_s": round(current.start_s, _TIME_DECIMALS),
                        "word_before": _text(previous),
                        "word_after": _text(current),
                        "reason": "Pausa entre duas palavras maior ou igual a --min-pause-s.",
                    }
                )
    fillers_checked = transcription.language.lower() == _FILLERS_LANGUAGE
    candidates.extend(_speech_candidates(window, params.min_pause_s, fillers_checked))
    candidates.sort(key=lambda item: (item["in_s"], item["out_s"], item["type"]))
    return {
        "source_id": safe_source_id,
        "language": transcription.language,
        "source_sha256": transcription.source_sha256,
        "fillers_checked": fillers_checked,
        "frame_rate": None if frame_rate is None else f"{frame_rate.numerator}/{frame_rate.denominator}",
        "keep": [{"source_id": safe_source_id, "in_s": start, "out_s": end} for start, end in _merge(keep)],
        "candidates": candidates,
    }
