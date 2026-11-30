"""Visão geral de uma fonte inteira para o modo Fonte (P2, S2): a tira de quadros e a onda do áudio.

Responsabilidade: gerar, para uma fonte de vídeo ou áudio do plano, (1) um JPEG em mosaico com `STRIP_TILES` quadros
espalhados pela duração inteira, que a barra de uso desenha como tira e a lista de fontes usa como miniatura, e (2) os
picos do áudio em `PEAK_BUCKETS` faixas iguais, que viram a onda sob a tira.

Decisões:
- Um FFmpeg por vez no servidor inteiro (`_RUN_LOCK`), com prazo próprio e fora das vagas por sessão: as vagas de
  `ProcessSlots` definem o teto de FFmpeg por sessão pelo número de tipos (`limits.PROCESS_KINDS`), e um tipo novo mudaria
  esse teto. O custo fica limitado a um processo a mais, em série, e cada resultado é guardado.
- A tira lê só quadros-chave (`-skip_frame nokey`) e o `fps` os repete para preencher os quadros pedidos: é rápida numa
  fonte longa e mostra o quadro-chave mais próximo de cada posição, o que basta para reconhecer o trecho.
- A tira lê o proxy da fonte quando ele existe (quem chama o passa, `ReviewManager.overview_read`) e, sem proxy, tenta o
  NVDEC antes da CPU, com retorno à CPU na falha: do original HEVC de 10 bits na CPU ela levava de 7 a 17 s por fonte de 2 a
  4 min (S04E52, 2026-11-29). O resultado é guardado pela identidade do original, venha do proxy ou dele: é uma miniatura,
  e as duas leituras mostram o mesmo trecho.
- Os picos vêm do áudio decodificado em mono a `PEAK_SAMPLE_RATE` Hz e reduzido em Python (o maior valor absoluto de cada
  faixa, escalado a 0 a 255). O PCM é lido de uma vez: cerca de 58 MB numa fonte de 4 h, o teto de duração das fontes.
- O resultado fica na memória do processo, pela identidade do arquivo (caminho, tamanho e `mtime_ns`) e pelo pedido.

ponytail: o cache vive na memória do servidor e some no `ui stop`; persistir em `.tmp/.review-cache` se abrir o modo Fonte
continuar lento a cada sessão mesmo lendo o proxy ou com NVDEC.
"""

from __future__ import annotations

import math
import os
import subprocess
import threading
from array import array
from typing import Any, Mapping

from ..contracts import EXIT_CODES, CliError
from .limits import (
    OVERVIEW_PEAKS_TIMEOUT_S,
    OVERVIEW_STRIP_TIMEOUT_S,
    PEAK_BUCKETS,
    PEAK_SAMPLE_RATE,
    STRIP_TILE_HEIGHT,
    STRIP_TILE_MAX_WIDTH,
    STRIP_TILES,
)
from .playback import finalize_process, kill_process, spawn_ffmpeg


_RUN_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[Any, ...], Any] = {}
_CACHE_MAX_ENTRIES = 256


def overview_failed() -> CliError:
    """Falha segura da tira ou dos picos (nunca repete caminho nem saída do FFmpeg)."""

    return CliError(code="OVERVIEW_FAILED", message="Não foi possível preparar a visão da fonte.",
                    exit_code=EXIT_CODES["OPERATION"])


def _identity(record: Mapping[str, Any]) -> tuple[str, int, int]:
    """Identidade do arquivo da fonte: caminho, tamanho e `mtime_ns` (um arquivo trocado gera de novo)."""

    try:
        info = os.stat(record["path"])
    except OSError as error:
        raise overview_failed() from error
    return str(record["path"]), info.st_size, info.st_mtime_ns


def _cached(key: tuple[Any, ...], build: Any) -> Any:
    """Resultado guardado da chave, ou o construído agora (em série com os outros FFmpeg desta visão)."""

    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key]
    with _RUN_LOCK:
        with _CACHE_LOCK:
            if key in _CACHE:
                return _CACHE[key]
        value = build()
        with _CACHE_LOCK:
            if len(_CACHE) >= _CACHE_MAX_ENTRIES:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = value
        return value


def tile_size(record: Mapping[str, Any]) -> tuple[int, int]:
    """Largura e altura de cada quadro da tira: altura fixa, largura pela proporção exibida da fonte, par e com teto."""

    width, height = int(record.get("video_width") or 16), int(record.get("video_height") or 9)
    tile_width = max(2, min(STRIP_TILE_MAX_WIDTH, 2 * round(STRIP_TILE_HEIGHT * width / max(1, height) / 2)))
    return tile_width, STRIP_TILE_HEIGHT


GPU_STRIP_CODECS = frozenset({"h264", "hevc"})
"""Codecs que a tira tenta decodificar pelo NVDEC; o ProRes das camadas com alfa (todo quadro é chave) fica na CPU."""


def strip_arguments(record: Mapping[str, Any], read_path: str | os.PathLike[str] | None = None, *,
                    gpu: bool = False) -> list[str]:
    """Comando do FFmpeg (sem o executável) da tira: `STRIP_TILES` quadros-chave em mosaico de uma linha, JPEG no stdout.

    `read_path` é o arquivo lido (o proxy da fonte; o original sem ele). `gpu` põe `-hwaccel cuda` antes da entrada; os
    quadros voltam à memória do sistema, e o resto do filtro é o mesmo.
    """

    duration = max(float(record["duration_seconds"]), 1e-3)
    tile_width, tile_height = tile_size(record)
    rate = STRIP_TILES / duration
    accel = ["-hwaccel", "cuda"] if gpu else []
    return [
        "-hide_banner", "-nostdin", "-loglevel", "error", "-skip_frame", "nokey", *accel,
        "-i", str(read_path if read_path is not None else record["path"]),
        "-map", "0:v:0", "-an",
        # `tpad` repete o último quadro-chave até cobrir a duração: numa fonte curta, com um quadro-chave só, o `fps` não
        # chegaria a `STRIP_TILES` quadros e o `tile` nunca emitiria o mosaico (saída vazia com código 0).
        "-vf", (f"tpad=stop_mode=clone:stop_duration={duration:.6f},fps={rate:.9f}:round=down,"
                f"scale={tile_width}:{tile_height},setsar=1,tile={STRIP_TILES}x1"),
        "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "5", "-pix_fmt", "yuvj420p", "-f", "image2pipe", "pipe:1",
    ]


def peaks_arguments(record: Mapping[str, Any]) -> list[str]:
    """Comando do FFmpeg (sem o executável) do áudio em mono, `PEAK_SAMPLE_RATE` Hz e PCM de 16 bits no stdout."""

    return [
        "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(record["path"]),
        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(PEAK_SAMPLE_RATE), "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
    ]


def _run_bytes(arguments: list[str], timeout_s: float) -> bytes:
    process = spawn_ffmpeg(arguments)
    try:
        output, _ = process.communicate(timeout=timeout_s)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        kill_process(process)
        raise overview_failed() from error
    finally:
        finalize_process(process)
    if process.returncode != 0:
        raise overview_failed()
    return output


def build_strip(record: Mapping[str, Any], read_path: str | os.PathLike[str] | None = None, *, gpu: bool = False,
                on_gpu_failure: Any = None) -> dict[str, Any]:
    """Tira da fonte de vídeo: `{"jpeg", "tiles", "tile_width", "tile_height"}` (guardada pela identidade do arquivo).

    `read_path` é o proxy da fonte (lido no lugar do original). Sem ele e com `gpu`, tenta o NVDEC em H.264 e HEVC; se a
    tentativa falha, `on_gpu_failure()` avisa quem decide a pausa da GPU e a tira sai pela CPU.
    """

    if record["kind"] != "video":
        raise CliError(code="ARGUMENT_INVALID", message="Esta fonte não tem imagem.", exit_code=EXIT_CODES["ARGUMENT"])
    tile_width, tile_height = tile_size(record)

    def run(use_gpu: bool) -> bytes:
        jpeg = _run_bytes(strip_arguments(record, read_path, gpu=use_gpu), OVERVIEW_STRIP_TIMEOUT_S)
        if not jpeg.startswith(b"\xff\xd8"):
            raise overview_failed()
        return jpeg

    def build() -> dict[str, Any]:
        jpeg = None
        if read_path is None and gpu and record.get("video_codec") in GPU_STRIP_CODECS:
            try:
                jpeg = run(True)
            except CliError:
                if on_gpu_failure is not None:
                    on_gpu_failure()
        if jpeg is None:
            jpeg = run(False)
        return {"jpeg": jpeg, "tiles": STRIP_TILES, "tile_width": tile_width, "tile_height": tile_height}

    return _cached(("strip", *_identity(record), STRIP_TILES, tile_width, tile_height), build)


def reduce_peaks(samples: array, buckets: int) -> list[int]:
    """Maior valor absoluto de cada uma das `buckets` faixas iguais, de 0 a 255 (faixa sem amostra vale 0)."""

    total = len(samples)
    if total == 0:
        return [0] * buckets
    peaks = []
    for index in range(buckets):
        start = index * total // buckets
        end = max(start + 1, (index + 1) * total // buckets) if start < total else start
        window = samples[start:end]
        peak = max(max(window), -min(window)) if window else 0
        peaks.append(min(255, math.ceil(peak * 255 / 32768)))
    return peaks


def build_peaks(record: Mapping[str, Any]) -> dict[str, Any]:
    """Picos do áudio da fonte: `{"buckets", "peaks", "has_audio"}`; fonte de vídeo sem faixa de áudio vem sem picos."""

    def build() -> dict[str, Any]:
        if not record.get("audio_codec"):
            return {"buckets": PEAK_BUCKETS, "peaks": [], "has_audio": False}
        raw = _run_bytes(peaks_arguments(record), OVERVIEW_PEAKS_TIMEOUT_S)
        samples = array("h")
        samples.frombytes(raw[: len(raw) - len(raw) % 2])
        return {"buckets": PEAK_BUCKETS, "peaks": reduce_peaks(samples, PEAK_BUCKETS), "has_audio": True}

    return _cached(("peaks", *_identity(record), PEAK_BUCKETS, PEAK_SAMPLE_RATE), build)
