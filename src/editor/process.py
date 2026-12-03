"""Execução controlada dos processos locais usados pela análise de mídia."""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from . import dependencies


class ProcessExecutionError(RuntimeError):
    """Indica ausência do executável, timeout ou falha operacional do processo."""

    def __init__(self, tool: str, *, missing: bool = False, timed_out: bool = False) -> None:
        self.tool = tool
        self.missing = missing
        self.timed_out = timed_out
        super().__init__(tool)


def _resolve_tool(tool: str) -> Path:
    """Resolve somente a ferramenta local permitida, sem aceitar comando montado."""

    executable = dependencies.resolve_executable(tool)
    if executable is None:
        raise ProcessExecutionError(tool, missing=True)
    return executable


def run_tool(
    tool: str,
    arguments: Sequence[str],
    *,
    timeout_seconds: float,
) -> subprocess.CompletedProcess[str]:
    """Executa uma ferramenta com lista de argumentos, sem shell e com timeout."""

    executable = _resolve_tool(tool)
    try:
        return subprocess.run(
            [str(executable), *(str(argument) for argument in arguments)],
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise ProcessExecutionError(tool, timed_out=True) from error
    except OSError as error:
        raise ProcessExecutionError(tool) from error


def stream_pcm(
    input_path: Path,
    sample_rate: int,
    on_chunk: Callable[[bytes], None],
    *,
    timeout_seconds: float,
) -> None:
    """Decodifica áudio para PCM float32 em streaming, limitando memória e shell."""

    executable = _resolve_tool("ffmpeg")
    arguments = [
        str(executable),
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(input_path),
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "-",
    ]
    child: subprocess.Popen[bytes] | None = None
    reader: threading.Thread | None = None
    stop_reader = threading.Event()
    started_at = time.monotonic()
    try:
        child = subprocess.Popen(
            arguments,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        assert child.stdout is not None
        chunks: queue.Queue[bytes | None | Exception] = queue.Queue(maxsize=1)

        def enqueue(item: bytes | None | Exception) -> None:
            """Entrega um evento ao consumidor sem bloquear o watchdog indefinidamente."""

            while not stop_reader.is_set():
                try:
                    chunks.put(item, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def read_stdout() -> None:
            """Lê stdout em segundo plano para manter o timeout independente do pipe."""

            try:
                while not stop_reader.is_set():
                    chunk = child.stdout.read(1024 * 1024)
                    if not chunk:
                        enqueue(None)
                        return
                    enqueue(chunk)
            except Exception as error:
                enqueue(error)

        reader = threading.Thread(target=read_stdout, name="editor-ffmpeg-reader", daemon=True)
        reader.start()
        deadline = started_at + timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProcessExecutionError("ffmpeg", timed_out=True)
            try:
                chunk = chunks.get(timeout=remaining)
            except queue.Empty as error:
                raise ProcessExecutionError("ffmpeg", timed_out=True) from error
            if chunk is None:
                break
            if isinstance(chunk, Exception):
                raise chunk
            on_chunk(chunk)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProcessExecutionError("ffmpeg", timed_out=True)
        try:
            return_code = child.wait(timeout=remaining)
        except subprocess.TimeoutExpired as error:
            raise ProcessExecutionError("ffmpeg", timed_out=True) from error
        if return_code != 0:
            raise ProcessExecutionError("ffmpeg")
    finally:
        stop_reader.set()
        if child is not None and child.poll() is None:
            try:
                child.kill()
            except OSError:
                pass
            try:
                child.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if child is not None and child.stdout is not None:
            try:
                child.stdout.close()
            except OSError:
                pass
        if reader is not None:
            reader.join(timeout=1)


CONCURRENT_POLL_S = 0.2
"""Intervalo com que `run_tools_concurrently` confere os processos, o pedido de cancelamento e o prazo."""


def run_tools_concurrently(
    tool: str,
    argument_lists: Sequence[Sequence[str]],
    *,
    timeout_seconds: float,
    cancel: threading.Event | None = None,
) -> list[int]:
    """Executa a mesma ferramenta várias vezes ao mesmo tempo, sem shell, e devolve o código de saída de cada uma.

    Feito para o render da full em trechos (`render/chunks.py`): o primeiro processo que sai com erro encerra os demais
    (eles voltam com código diferente de zero), porque o resultado só vale com todos os trechos. `cancel` encerra todos
    por pedido de quem chamou (falha do áudio, que roda em paralelo), e o prazo único encerra todos e levanta
    `ProcessExecutionError(timed_out=True)`. Saída e erro vão para o nulo, como no `run_tool`, cujo stderr ninguém lê; em
    qualquer desfecho, inclusive exceção, nenhum processo fica vivo.
    """

    executable = _resolve_tool(tool)
    children: list[subprocess.Popen[bytes]] = []
    deadline = time.monotonic() + timeout_seconds
    try:
        for arguments in argument_lists:
            children.append(
                subprocess.Popen(
                    [str(executable), *(str(argument) for argument in arguments)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    shell=False,
                )
            )
        while True:
            codes = [child.poll() for child in children]
            if all(code is not None for code in codes):
                return [int(code) for code in codes if code is not None]
            if any(code not in (None, 0) for code in codes) or (cancel is not None and cancel.is_set()):
                _kill_all(children)
                return [int(child.returncode if child.returncode is not None else -1) for child in children]
            if time.monotonic() >= deadline:
                raise ProcessExecutionError(tool, timed_out=True)
            time.sleep(CONCURRENT_POLL_S)
    except OSError as error:
        raise ProcessExecutionError(tool) from error
    finally:
        _kill_all(children)


def _kill_all(children: Sequence[subprocess.Popen[bytes]]) -> None:
    """Encerra os processos ainda vivos e espera cada um sair, sem deixar órfãos."""

    for child in children:
        if child.poll() is None:
            try:
                child.kill()
            except OSError:
                pass
    for child in children:
        try:
            child.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
