"""Leitura única da transcrição publicada (`analysis/transcription/<source_id>.json`) para os comandos somente leitura.

Responsabilidade: localizar o artefato do `analyze transcribe` sem seguir link, ler com teto de tamanho,
validar o formato e devolver as palavras em ordem de fala junto da identidade da fonte (caminho, tamanho
e duração registrados). É a fonte única dessa leitura: `captions suggest` e `cuts suggest` a consomem,
de modo que as duas recusam o mesmo arquivo pelos mesmos motivos e com as mesmas mensagens.

Fluxo: `read_transcription` -> `locate_transcription` (ausente é `ANALYSIS_REQUIRED`, link ou tipo
especial é `ANALYSIS_INVALID`) -> `_read_document` (16 MiB, UTF-8 estrito, sem chave duplicada) ->
`_parse_transcription` (schema 1, identidade, tempos finitos e ordenados).

Os erros públicos têm mensagem fixa: nunca ecoam argumento nem conteúdo do arquivo.
"""

from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import EXIT_CODES, CliError, reject_duplicate_json_keys
from ..dependencies import is_regular_path


# Teto de leitura da transcrição publicada: uma hora de fala tem cerca de 1 MiB, então 16 MiB deixa
# folga larga e ainda barra um arquivo adulterado antes de ele virar objeto em memória.
MAX_TRANSCRIPTION_BYTES = 16 * 1024 * 1024

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
_TRANSCRIPTION_SCHEMA_VERSION = 1
_MAX_LANGUAGE_CHARS = 32


# --- Erros públicos (mensagens fixas, sem eco de argumento nem de conteúdo) --------------------------


def required_error() -> CliError:
    """Transcrição ainda não publicada para a fonte: o agente precisa rodar `analyze transcribe`."""

    return CliError(
        code="ANALYSIS_REQUIRED",
        message="A transcrição da fonte ainda não foi publicada.",
        exit_code=EXIT_CODES["STATE"],
    )


def invalid_error() -> CliError:
    """Transcrição presente mas fora do formato publicado; serve a qualquer falha de leitura ou de schema."""

    return CliError(
        code="ANALYSIS_INVALID",
        message="A transcrição publicada da fonte não está no formato esperado.",
        exit_code=EXIT_CODES["STATE"],
    )


# --- Modelo lido ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Word:
    """Palavra da transcrição, com o índice do segmento de origem (a regra (a) de `captions` quebra na troca)."""

    segment: int
    text: str
    start_s: float
    end_s: float
    probability: float | None


@dataclass(frozen=True)
class Transcription:
    """Parte da transcrição publicada que os consumidores usam: identidade da fonte e palavras em ordem.

    `source_path` e `source_size_bytes` vêm do registro do publicador e ficam `None` quando ausentes ou
    fora do tipo: `captions suggest` nunca os usou e continua aceitando o artefato sem eles; quem os
    exige (`cuts suggest`) recusa o `None` como `ANALYSIS_INVALID`.
    """

    language: str
    source_sha256: str
    source_duration_seconds: float
    source_path: str | None
    source_size_bytes: int | None
    words: tuple[Word, ...]


# --- Localização e leitura --------------------------------------------------------------------------------


def locate_transcription(root: Path, source_id: str) -> Path:
    """Deriva `analysis/transcription/<id>.json` só do ID já validado, sem seguir links nem reparse points.

    Componente ausente é `ANALYSIS_REQUIRED` (nada publicado ainda); componente que existe mas é link,
    junction ou tipo especial é `ANALYSIS_INVALID`, porque o artefato publicado é sempre arquivo regular
    dentro de pastas regulares e este módulo nunca segue um redirecionamento para fora do trabalho.
    """

    current = root
    for name, is_directory in (("analysis", True), ("transcription", True), (f"{source_id}.json", False)):
        current = current / name
        if not os.path.lexists(current):
            raise required_error()
        if not is_regular_path(current, directory=is_directory):
            raise invalid_error()
    return current


def _read_document(path: Path) -> Any:
    """Lê o JSON com teto de tamanho, UTF-8 estrito e chaves duplicadas recusadas; qualquer falha é formato inválido."""

    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_TRANSCRIPTION_BYTES + 1)
        if len(raw) <= MAX_TRANSCRIPTION_BYTES:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_json_keys)
    except (OSError, ValueError, RecursionError):
        # ValueError cobre JSON inválido, chave duplicada e UTF-8 inválido; RecursionError cobre
        # aninhamento adversarial, que de outro modo viraria falha interna.
        pass
    raise invalid_error()


def _object(value: Any) -> dict[str, Any]:
    """Exige objeto JSON; o resto é formato inválido."""

    if not isinstance(value, dict):
        raise invalid_error()
    return value


def _list(value: Any) -> list[Any]:
    """Exige lista JSON não vazia; o artefato publicado nunca tem segmento nem palavras vazios."""

    if not isinstance(value, list) or not value:
        raise invalid_error()
    return value


def _finite_number(value: Any) -> float:
    """Aceita só número JSON finito (nunca booleano), inclusive o que estoura float, que é recusado."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise invalid_error()
    try:
        number = float(value)
    except OverflowError:
        raise invalid_error() from None
    if not math.isfinite(number):
        raise invalid_error()
    return number


def _time_span(item: dict[str, Any]) -> tuple[float, float]:
    """Lê `start_s` e `end_s` de um segmento ou palavra: finitos, não negativos e com início menor que o fim."""

    start = _finite_number(item.get("start_s"))
    end = _finite_number(item.get("end_s"))
    if start < 0 or end <= start:
        raise invalid_error()
    return start, end


def _parse_word(segment_index: int, raw: Any) -> Word:
    """Valida palavra, tempos e probabilidade opcional, com a mesma regra finita do publicador.

    `transcription._probability` não impõe faixa [0, 1]; este consumidor preserva o valor publicado.
    """

    entry = _object(raw)
    text = entry.get("word")
    if not isinstance(text, str):
        raise invalid_error()
    start, end = _time_span(entry)
    probability = _finite_number(entry["probability"]) if "probability" in entry else None
    return Word(segment=segment_index, text=text, start_s=start, end_s=end, probability=probability)


def _parse_transcription(document: Any, source_id: str) -> Transcription:
    """Valida o artefato publicado pelo `analyze transcribe` e achata as palavras em ordem de fala.

    Confere versão do schema, identidade da fonte (o `source.id` do artefato deve ser o pedido, senão
    o `source_sha256` devolvido seria de outra fonte), idioma e, palavra a palavra, tempos finitos e
    início não decrescente (palavra fora de ordem recusa o arquivo inteiro em vez de gerar resultado
    com tempo regressivo).
    """

    root = _object(document)
    source = _object(root.get("source"))
    transcription = _object(root.get("transcription"))
    sha256 = source.get("sha256")
    language = transcription.get("language")
    if (
        type(root.get("schema_version")) is not int
        or root.get("schema_version") != _TRANSCRIPTION_SCHEMA_VERSION
        or source.get("id") != source_id
        or not isinstance(sha256, str)
        or not _SHA256_PATTERN.fullmatch(sha256)
        or not isinstance(language, str)
        or not 0 < len(language) <= _MAX_LANGUAGE_CHARS
    ):
        raise invalid_error()

    duration = _finite_number(source.get("duration_seconds"))
    if duration <= 0:
        raise invalid_error()
    words: list[Word] = []
    previous_start = previous_end = 0.0
    for segment_index, raw_segment in enumerate(_list(transcription.get("segments"))):
        segment = _object(raw_segment)
        segment_start, segment_end = _time_span(segment)
        if segment_end > duration or not isinstance(segment.get("text"), str):
            raise invalid_error()
        for raw_word in _list(segment.get("words")):
            word = _parse_word(segment_index, raw_word)
            # O publicador limita palavras ao segmento; sobreposição é permitida, regressão não.
            if (
                word.start_s < previous_start
                or word.end_s < previous_end
                or word.start_s < segment_start
                or word.end_s > segment_end
            ):
                raise invalid_error()
            previous_start, previous_end = word.start_s, word.end_s
            words.append(word)
    path = source.get("path")
    size_bytes = source.get("size_bytes")
    return Transcription(
        language=language,
        source_sha256=sha256,
        source_duration_seconds=duration,
        source_path=path if isinstance(path, str) and path else None,
        source_size_bytes=size_bytes if type(size_bytes) is int and size_bytes >= 0 else None,
        words=tuple(words),
    )


def read_transcription(root: Path, source_id: str) -> Transcription:
    """Lê e valida a transcrição publicada de `source_id` no trabalho `root` (já validado), sem escrever nada.

    `source_id` deve vir já validado por `validate_source_id`: ele compõe o nome do arquivo.
    """

    return _parse_transcription(_read_document(locate_transcription(root, source_id)), source_id)
