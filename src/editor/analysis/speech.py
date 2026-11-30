"""Fala detectada de uma fonte, lida da análise de silêncio publicada (`analysis/audio/<source_id>.json`).

Responsabilidade: dar ao ducking (phase 19) os trechos de fala de uma fonte em tempos DA FONTE e fixar a regra de "a
análise é desta fonte". A fala é o complemento do silêncio já detectado (`analysis/audio.py`: limiar
`SILENCE_THRESHOLD_DBFS` e duração mínima `SILENCE_MIN_DURATION_SECONDS`), sem transcrição: a transcrição não registra o
modelo usado. Não roda análise, não grava arquivo e não usa rede.

Fluxo: `read_speech` -> `locate_audio_analysis` (ausente é `ANALYSIS_REQUIRED`; link, junction ou tipo especial é
`ANALYSIS_INVALID`) -> `_read_document` (teto de `MAX_AUDIO_ANALYSIS_BYTES`, UTF-8 estrito, sem chave duplicada) ->
`same_source` contra o tamanho e a duração da fonte atual (`ANALYSIS_STALE`) -> complemento do silêncio.

Fonte única da regra "mesma fonte" (`same_source`): `cuts suggest` a usa para a transcrição e o ducking para a análise de
áudio, as duas por tamanho e duração em 6 casas, sem recalcular SHA-256.

Os erros públicos têm mensagem fixa: nunca ecoam argumento nem conteúdo do arquivo.

ponytail: a aprovação não guarda hash da análise, então refazer a análise de uma fonte de mesmo tamanho e duração pode mudar
a curva do ducking da full sem `APPROVAL_STALE`; guardar o hash da análise na aprovação (v3) quando essa troca silenciosa
for um problema.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from ..contracts import EXIT_CODES, CliError, reject_duplicate_json_keys
from ..dependencies import is_regular_path
from .audio import MAX_AUDIO_WINDOWS

SOURCE_DURATION_DECIMALS = 6
"""Casas em que a duração registrada e a duração atual da fonte são comparadas."""

MAX_AUDIO_ANALYSIS_BYTES = 32 * 1024 * 1024
"""Teto de leitura do artefato: `MAX_AUDIO_WINDOWS` janelas de cerca de 91 bytes somam 23 MiB no pior caso (tempos de seis
casas e dBFS de três dígitos), e os intervalos de silêncio, no máximo um por 0,3 s de uma fonte de até 1 h, acrescentam
poucos MiB; 32 MiB cabe tudo e ainda barra um arquivo adulterado antes de virar objeto em memória."""

_AUDIO_SCHEMA_VERSION = 1
_SLIVER_S = 1e-6
"""Fala mais curta que isto é ruído de arredondamento do complemento, não fala."""


# --- Erros públicos (mensagens fixas, sem eco de argumento nem de conteúdo) --------------------------------------


def required_error() -> CliError:
    """Fonte de voz sem análise de áudio publicada: o agente precisa rodar `analyze audio`."""

    return CliError(
        code="ANALYSIS_REQUIRED",
        message="A análise de áudio de uma fonte de voz do ducking ainda não foi publicada; rode analyze audio nela.",
        exit_code=EXIT_CODES["STATE"],
    )


def stale_error() -> CliError:
    """Análise de áudio que não é da fonte atual (outro tamanho ou outra duração)."""

    return CliError(
        code="ANALYSIS_STALE",
        message="A análise de áudio não corresponde à fonte atual; analise a fonte de novo.",
        exit_code=EXIT_CODES["STATE"],
    )


def invalid_error() -> CliError:
    """Análise de áudio presente mas fora do formato publicado; serve a qualquer falha de leitura ou de schema."""

    return CliError(
        code="ANALYSIS_INVALID",
        message="A análise de áudio publicada da fonte não está no formato esperado.",
        exit_code=EXIT_CODES["STATE"],
    )


# --- Regra única de "mesma fonte" -------------------------------------------------------------------------------


def same_source(
    size_bytes: int, duration_seconds: float | None, recorded_size_bytes: int, recorded_duration_seconds: float
) -> bool:
    """Diz se o tamanho e a duração da fonte atual são os registrados na análise ou na transcrição.

    A prova é por `size_bytes` e `duration_seconds` (6 casas), sem SHA-256: barata e suficiente para pegar fonte trocada ou
    regravada. É a decisão 12 da phase 16 (`cuts suggest`), agora compartilhada com o ducking.
    """

    return (
        size_bytes == recorded_size_bytes
        and duration_seconds is not None
        and round(duration_seconds, SOURCE_DURATION_DECIMALS) == round(recorded_duration_seconds, SOURCE_DURATION_DECIMALS)
    )


# --- Localização e leitura --------------------------------------------------------------------------------------


def locate_audio_analysis(root: Path, source_id: str) -> Path:
    """Deriva `analysis/audio/<id>.json` só do ID já validado, sem seguir links nem reparse points.

    Componente ausente é `ANALYSIS_REQUIRED`; componente que existe mas é link, junction ou tipo especial é
    `ANALYSIS_INVALID`, porque o artefato publicado é sempre arquivo regular em pastas regulares (mesmo padrão de
    `transcript.locate_transcription`).
    """

    current = root
    for name, is_directory in (("analysis", True), ("audio", True), (f"{source_id}.json", False)):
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
            raw = stream.read(MAX_AUDIO_ANALYSIS_BYTES + 1)
        if len(raw) <= MAX_AUDIO_ANALYSIS_BYTES:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_json_keys)
    except (OSError, ValueError, RecursionError):
        # ValueError cobre JSON inválido, chave duplicada e UTF-8 inválido; RecursionError cobre aninhamento adversarial.
        pass
    raise invalid_error()


def _finite_number(value: Any) -> float:
    """Aceita só número JSON finito (nunca booleano)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise invalid_error()
    try:
        number = float(value)
    except OverflowError:
        raise invalid_error() from None
    if not math.isfinite(number):
        raise invalid_error()
    return number


def _silence_intervals(audio: Any, duration_s: float) -> list[tuple[float, float]]:
    """Intervalos de silêncio do artefato: ordenados, sem sobreposição e dentro da duração; fora disso é formato inválido."""

    if not isinstance(audio, dict) or not isinstance(audio.get("silence"), list):
        raise invalid_error()
    items = audio["silence"]
    if len(items) > MAX_AUDIO_WINDOWS:
        raise invalid_error()
    intervals: list[tuple[float, float]] = []
    cursor = 0.0
    for item in items:
        if not isinstance(item, dict):
            raise invalid_error()
        start, end = _finite_number(item.get("start_s")), _finite_number(item.get("end_s"))
        if start < cursor or end <= start or end > duration_s + _SLIVER_S:
            raise invalid_error()
        intervals.append((start, end))
        cursor = end
    return intervals


def read_speech(root: Path, source_id: str, size_bytes: int, duration_seconds: float | None) -> tuple[tuple[float, float], ...]:
    """Trechos de fala da fonte `source_id`, em tempos da fonte, como complemento do silêncio da análise publicada.

    `size_bytes` e `duration_seconds` são os da fonte ATUAL (já inspecionada pela validação do plano); a análise de outro
    tamanho ou duração é `ANALYSIS_STALE`. Fonte toda em silêncio devolve vazio; sem silêncio, a fonte inteira é fala.
    """

    document = _read_document(locate_audio_analysis(root, source_id))
    if not isinstance(document, dict) or document.get("schema_version") != _AUDIO_SCHEMA_VERSION:
        raise invalid_error()
    source = document.get("source")
    if not isinstance(source, dict) or isinstance(source.get("size_bytes"), bool) or not isinstance(source.get("size_bytes"), int):
        raise invalid_error()
    recorded_duration = _finite_number(source.get("duration_seconds"))
    if recorded_duration <= 0:
        raise invalid_error()
    if not same_source(size_bytes, duration_seconds, source["size_bytes"], recorded_duration):
        raise stale_error()
    speech: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in _silence_intervals(document.get("audio"), recorded_duration):
        if start - cursor > _SLIVER_S:
            speech.append((cursor, start))
        cursor = end
    if recorded_duration - cursor > _SLIVER_S:
        speech.append((cursor, recorded_duration))
    return tuple(speech)
