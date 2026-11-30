"""Serialização das legendas do plano em SRT e VTT (phase 20): módulo puro, sem I/O.

Responsabilidade única: transformar as ocorrências de `captions` (as de `validation["captions"]["occurrences"]`,
já em tempo de timeline) e os itens do plano nos bytes de um arquivo `.srt` ou `.vtt`. Quem lê o plano, confere a
aprovação e publica o arquivo é o comando `render captions` (`cli.py`, `workdir.publish_captions_atomic`).

Decisões:
- Um cue por ocorrência, na ordem dos tempos (`start_s`, depois o número do item); o texto é o do item, então um item
  com duas ocorrências vira dois cues. Itens `unplaced` não têm ocorrência e ficam fora por construção.
- Os tempos vêm prontos da timeline e NÃO são recalculados aqui; só viram milissegundos inteiros, arredondados meio
  para cima em `Decimal` (sem o erro do ponto flutuante: 1,2345 s é 1.235 ms, não 1.234).
- Só as quebras explícitas do texto entram, com a normalização de `_layer_text` (CRLF e CR viram LF); a quebra
  automática do grafo NÃO entra (o player da legenda quebra a linha como quiser). Linhas vazias ou só de espaço saem,
  porque uma linha vazia encerraria o cue nos dois formatos.
- Saída em UTF-8 sem BOM e com LF em tudo. No VTT o texto escapa `&`, `<` e `>` (nessa ordem, para o `&` dos
  escapes não ser escapado de novo); isso também impede um `-->` do texto de parecer a linha de tempo de um cue.
  O SRT não tem escape.

ponytail: o VTT sai sem identificador de cue, sem estilo e sem posição (a caixa da legenda queimada não se traduz em
`line`/`position`); acrescentar quando algum player alvo exigir.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..workdir import CAPTION_FORMATS
from .ffmpeg_graph import _layer_text

SUBTITLE_FORMATS = CAPTION_FORMATS
"""Formatos de `render captions --format` (`workdir.CAPTION_FORMATS`, fonte única, que o `init` também reconhece na raiz);
a CLI recusa o resto com `ARGUMENT_INVALID` antes de chegar aqui."""

_MS_PER_SECOND = Decimal(1000)


def _milliseconds(seconds: float) -> int:
    """Segundos da timeline em milissegundos inteiros, arredondando meio para cima sobre a forma decimal mais curta do número."""

    return int((Decimal(repr(float(seconds))) * _MS_PER_SECOND).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _timestamp(milliseconds: int, separator: str) -> str:
    """`HH:MM:SS<separador>mmm` com horas de pelo menos dois dígitos (`,` no SRT e `.` no VTT)."""

    seconds, millis = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}{separator}{millis:03d}"


def _cue_lines(text: str) -> list[str]:
    """Linhas do cue: quebras explícitas normalizadas pela regra única do grafo, sem as vazias ou só de espaço."""

    # `wrap=False` devolve só a normalização de CRLF/CR para LF de `_layer_text`: a regra fica numa fonte só.
    normalized = _layer_text(text, wrap=False, size_px=1, box_width=1)
    return [line for line in normalized.split("\n") if line.strip()]


def subtitle_document(
    fmt: str, occurrences: Sequence[Mapping[str, Any]], items: Sequence[Mapping[str, Any]]
) -> bytes:
    """Bytes do arquivo de legenda no formato `fmt` (`srt` ou `vtt`) para as ocorrências dadas.

    `occurrences` traz `item` (número de 1 em diante em `items`), `start_s` e `end_s` da timeline; `items` são os
    `captions.items` do plano. Formato fora de `SUBTITLE_FORMATS` é erro de programação do chamador (`ValueError`).
    """

    if fmt not in SUBTITLE_FORMATS:
        raise ValueError("formato de legenda desconhecido")
    separator = "," if fmt == "srt" else "."
    ordered = sorted(occurrences, key=lambda cue: (float(cue["start_s"]), int(cue["item"])))
    blocks: list[str] = []
    for index, cue in enumerate(ordered, start=1):
        lines = _cue_lines(str(items[int(cue["item"]) - 1]["text"]))
        if fmt == "vtt":
            lines = [line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") for line in lines]
        timing = (
            f"{_timestamp(_milliseconds(cue['start_s']), separator)} --> "
            f"{_timestamp(_milliseconds(cue['end_s']), separator)}"
        )
        head = f"{index}\n{timing}" if fmt == "srt" else timing
        blocks.append("\n".join([head, *lines]) + "\n\n")
    prefix = "WEBVTT\n\n" if fmt == "vtt" else ""
    return (prefix + "".join(blocks)).encode("utf-8")
