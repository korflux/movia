"""Fala original em frases curtas a partir da transcrição publicada (`editor captions suggest`).

Responsabilidade: entregar ao agente, em frases curtas e com tempos da fonte, o texto original que
ele vai traduzir para as legendas. O módulo é somente leitura: lê `analysis/transcription/<id>.json`
(o artefato de `analysis/transcription.py`) pela leitura única de `analysis/transcript.py`, que valida
o formato, quebra as palavras pela regra da decisão 12 da spec da phase 6 e responde só no envelope;
não escreve arquivo, não traduz, não usa rede nem processo externo.

Fluxo: validar argumentos (antes de tocar no trabalho) -> validar o trabalho -> localizar a
transcrição, ler e validar o formato (`transcript.read_transcription`) -> filtrar a janela ->
quebrar em frases -> responder.

Pontos de extensão: as constantes `SUGGEST_*` abaixo são a fonte única de padrões, faixas, pausa e
pontuação de fecho; `capabilities` (T4) as lê daqui em vez de repeti-las.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..contracts import EXIT_CODES, CliError
from ..workdir import validate_source_id, validate_workdir
from .transcript import Word, read_transcription


# --- Constantes do contrato (fonte única) -----------------------------------------------------------

# `max_chars`: tamanho máximo da frase em caracteres (84 = duas linhas de 42).
SUGGEST_MAX_CHARS_DEFAULT = 84
SUGGEST_MAX_CHARS_MIN = 20
SUGGEST_MAX_CHARS_MAX = 200
# `max_duration_s`: duração máxima da frase, do início da primeira palavra ao fim da última.
SUGGEST_MAX_DURATION_DEFAULT_S = 6.0
SUGGEST_MAX_DURATION_MIN_S = 1.0
SUGGEST_MAX_DURATION_MAX_S = 10.0
# Pausa, em segundos, entre o fim de uma palavra e o início da próxima que fecha a frase (>=).
SUGGEST_PAUSE_BREAK_S = 0.6
# Fim literal de palavra que fecha a frase.
SUGGEST_SENTENCE_END_CHARS = (".", "?", "!", "…")

# Casas decimais do artefato publicado (`analysis/transcription.py` arredonda em 6): comparar
# diferenças de tempo nesta precisão evita que `3.3 - 2.7 = 0.5999999999999996` esconda uma pausa
# de exatamente 0,6 s.
_TIME_DECIMALS = 6
# Argumentos numéricos da CLI chegam como texto: só decimais sem sinal nem notação científica, o que
# recusa `nan`, `inf`, `1e3`, `1_0` e negativos antes de qualquer conversão.
_DECIMAL_PATTERN = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9})?")


# --- Erros públicos (mensagens fixas, sem eco de argumento nem de conteúdo) --------------------------


def _argument_error(message: str) -> CliError:
    """Erro de argumento fora da faixa; a mensagem nomeia a regra e nunca o valor recebido."""

    return CliError(code="ARGUMENT_INVALID", message=message, exit_code=EXIT_CODES["ARGUMENT"])


# --- Validação dos argumentos --------------------------------------------------------------------------


def parse_decimal(raw: str) -> float | None:
    """Converte texto decimal sem sinal em float, ou devolve None quando não segue o formato."""

    if not _DECIMAL_PATTERN.fullmatch(raw):
        return None
    return float(raw)


def parse_window(start_s: str | None, end_s: str | None) -> tuple[float, float | None]:
    """Valida `--start-s` e `--end-s`: finitos, >= 0 e início menor que o fim (padrão: transcrição inteira)."""

    message = "A janela deve usar --start-s maior ou igual a 0 e --end-s maior que --start-s, em segundos."
    start = 0.0 if start_s is None else parse_decimal(start_s)
    end = None if end_s is None else parse_decimal(end_s)
    if start is None or (end_s is not None and end is None) or (end is not None and end <= start):
        raise _argument_error(message)
    return start, end


def _parse_max_chars(raw: str | None) -> int:
    """Valida `--max-chars`: inteiro de `SUGGEST_MAX_CHARS_MIN` a `SUGGEST_MAX_CHARS_MAX`."""

    if raw is None:
        return SUGGEST_MAX_CHARS_DEFAULT
    if raw.isascii() and raw.isdecimal() and len(raw) <= 9:
        value = int(raw)
        if SUGGEST_MAX_CHARS_MIN <= value <= SUGGEST_MAX_CHARS_MAX:
            return value
    raise _argument_error(
        f"O argumento --max-chars deve ser um inteiro de {SUGGEST_MAX_CHARS_MIN} a {SUGGEST_MAX_CHARS_MAX}."
    )


def _parse_max_duration(raw: str | None) -> float:
    """Valida `--max-duration-s`: número de `SUGGEST_MAX_DURATION_MIN_S` a `SUGGEST_MAX_DURATION_MAX_S`."""

    if raw is None:
        return SUGGEST_MAX_DURATION_DEFAULT_S
    value = parse_decimal(raw)
    if value is not None and SUGGEST_MAX_DURATION_MIN_S <= value <= SUGGEST_MAX_DURATION_MAX_S:
        return value
    raise _argument_error(
        "O argumento --max-duration-s deve ser um número de "
        f"{SUGGEST_MAX_DURATION_MIN_S:g} a {SUGGEST_MAX_DURATION_MAX_S:g} segundos."
    )


# --- Quebra em frases (decisão 12) ----------------------------------------------------------------------


def _breaks_before(
    phrase: list[Word],
    phrase_text: str,
    word: Word,
    max_chars: int,
    max_duration_s: float,
) -> bool:
    """Diz se a frase em curso deve fechar ANTES de receber `word`, pelas regras (a) a (d) da decisão 12.

    (e), a pontuação de fecho, é decidida depois que a palavra entra, em `_chunk_words`. Uma única
    palavra nunca é partida: se ela sozinha excede `max_chars` ou `max_duration_s`, forma uma frase
    própria (a frase em curso já fechou pela regra que a palavra disparou).
    """

    previous = phrase[-1]
    return (
        word.segment != previous.segment  # (a) troca de segmento da transcrição
        or len((phrase_text + word.text).strip()) > max_chars  # (b) a palavra estouraria os caracteres
        or round(word.end_s - phrase[0].start_s, _TIME_DECIMALS) > max_duration_s  # (c) estouraria a duração
        or round(word.start_s - previous.end_s, _TIME_DECIMALS) >= SUGGEST_PAUSE_BREAK_S  # (d) pausa
    )


def _serialize_chunk(phrase: list[Word]) -> dict[str, Any]:
    """Monta a frase da resposta: tempos da primeira e da última palavra, texto, palavras e menor probabilidade.

    `words[].word` mantém o texto como publicado (com o espaço inicial do Whisper), de modo que
    `"".join(...)` reproduz `text` em qualquer idioma, inclusive nos sem espaço entre palavras.
    `min_probability` é a menor `probability` entre as palavras que a têm, ou `None` se nenhuma tiver.
    """

    probabilities = [word.probability for word in phrase if word.probability is not None]
    return {
        "in_s": phrase[0].start_s,
        "out_s": phrase[-1].end_s,
        "text": "".join(word.text for word in phrase).strip(),
        "words": [
            {"word": word.text, "start_s": word.start_s, "end_s": word.end_s}
            | ({} if word.probability is None else {"probability": word.probability})
            for word in phrase
        ],
        "min_probability": min(probabilities) if probabilities else None,
    }


def _chunk_words(words: list[Word], max_chars: int, max_duration_s: float) -> list[dict[str, Any]]:
    """Percorre as palavras em ordem e fecha a frase pelas cinco regras da decisão 12."""

    chunks: list[dict[str, Any]] = []
    phrase: list[Word] = []
    phrase_text = ""
    for word in words:
        if phrase and _breaks_before(phrase, phrase_text, word, max_chars, max_duration_s):
            chunks.append(_serialize_chunk(phrase))
            phrase, phrase_text = [], ""
        phrase.append(word)
        phrase_text += word.text
        if word.text.rstrip().endswith(SUGGEST_SENTENCE_END_CHARS):  # (e) pontuação de fecho
            chunks.append(_serialize_chunk(phrase))
            phrase, phrase_text = [], ""
    if phrase:
        chunks.append(_serialize_chunk(phrase))
    return chunks


# --- Ponto de entrada ------------------------------------------------------------------------------------


def suggest_captions(
    workdir: str | Path,
    source_id: str,
    *,
    start_s: str | None = None,
    end_s: str | None = None,
    max_chars: str | None = None,
    max_duration_s: str | None = None,
) -> dict[str, Any]:
    """Quebra a fala original da fonte em frases curtas com tempos, sem escrever nada no trabalho.

    Pertencimento à janela: uma palavra entra quando seu INÍCIO está em `[start_s, end_s)`, intervalo
    aberto à direita. É a regra mais previsível porque janelas vizinhas (`[0, 10)` e `[10, 20)`) particionam
    a fala: nenhuma palavra some nem aparece duas vezes, o que não vale para "palavra inteira dentro",
    que perderia a palavra que cruza a fronteira. Consequência documentada: o `out_s` da última frase
    pode passar de `end_s` pela cauda da última palavra. Palavra só de espaços não conta e é ignorada.

    `ponytail: palavra indivisível pode exceder max_chars ou max_duration_s sozinha, definir subdivisão editorial se houver demanda por limites absolutos`;
    `ponytail: uma transcrição por fonte (a do último analyze transcribe), guardar uma por idioma quando o fluxo de cruzar idiomas pesar`;
    `ponytail: o limite de caracteres conta caracteres, não largura de glifo, medir glifos se a quebra da legenda desbordar a caixa`.
    """

    safe_source_id = validate_source_id(source_id)
    window_start, window_end = parse_window(start_s, end_s)
    char_limit = _parse_max_chars(max_chars)
    duration_limit = _parse_max_duration(max_duration_s)

    root = validate_workdir(workdir)
    transcription = read_transcription(root, safe_source_id)
    window_words = [
        word
        for word in transcription.words
        if word.text.strip()
        and word.start_s >= window_start
        and (window_end is None or word.start_s < window_end)
    ]
    return {
        "source_id": safe_source_id,
        "language": transcription.language,
        "source_sha256": transcription.source_sha256,
        "chunks": _chunk_words(window_words, char_limit, duration_limit),
    }
