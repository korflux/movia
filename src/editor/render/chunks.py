"""Render da full em trechos paralelos (2.25.0): vídeo em processos simultâneos, áudio numa passada só, junção sem recodificar.

Por que existe: o render num único FFmpeg é limitado pela decodificação em série da timeline (um segmento por vez) e
usava 4 a 5 das 20 threads da máquina de referência; no S04E54 (20 min, 266 segmentos, 66 fontes) levou 838 s. Em 4
trechos paralelos o mesmo vídeo saiu 3,6 vezes mais rápido no teste de 6 min, cada processo abrindo só as fontes do seu
trecho (o que também faz as janelas de decode voltarem a valer e derruba o pico de memória).

Fluxo de `render_full_in_chunks`:
1. os trechos de vídeo (`plan_chunks`) começam juntos (`process.run_tools_concurrently`), cada um com o grafo da full
   restrito à sua janela de tempo (`build_ffmpeg_graph(time_window=...)`), sem áudio, com o encoder e o preset pedidos;
2. enquanto isso, nesta thread, sai o ganho de normalização (`measure_timeline`, do cache ou medido) e o áudio inteiro da
   timeline: o mix gravado (`render_mix`) passa por ganho, limiter e AAC com o mesmo comando da medição
   (`loudness.encoded_audio_arguments`), então a sonoridade medida é a publicada;
3. os trechos são juntados pelo demuxer `concat` com `-c copy`, com o áudio, num MP4 `+faststart`, que passa pela mesma
   validação da full de sempre antes da publicação atômica.

Igualdade com o render num processo só: as emendas caem sempre em cortes de segmento fora de camadas de imagem e vídeo, e a
full segue a grade de quadros do plano (`ffmpeg_graph._frame_grid_chain`), então cada trecho tem exatamente os quadros
crus que o grafo único teria nas mesmas vagas (`tests/test_full_chunks.py`). Sem grade (fonte sem taxa conhecida), com
`profile.filter` (a cadeia livre pode ter filtro com estado entre quadros, como `tmix` ou `hqdn3d`) ou com timeline
curta, não há trechos e a full é a de sempre.

Falha: trecho que falha num modo de aceleração refaz todos no próximo (GPU, depois CPU); se nenhum serve, ou se a junção
ou a validação do arquivo juntado falham, o chamador volta ao render num processo só (`ChunkedRenderUnavailable`). Prazo
estourado é `RENDER_FAILED`, como no render único. Temporários (trechos, scripts, lista, áudio, mix) ficam em `.tmp` e saem em qualquer desfecho.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path
import threading
from typing import Any

from .. import media, process
from ..contracts import CliError, EXIT_CODES
from ..workdir import FullLayout
from .ffmpeg_graph import FfmpegGraph, build_ffmpeg_graph, timeline_frame_rate
from .live import _without_audio
from .loudness import LoudnessGain, encoded_audio_arguments, render_mix
from .preview import (
    FULL_AUDIO_BITRATE,
    _accel_modes,
    _build_ffmpeg_arguments,
    _cleanup_filter_script,
    _cleanup_staging,
    _create_filter_script,
    _create_staging_file,
    _decode_summary,
    _error,
    _number,
    _require_encoders,
    _validate_rendered_preview,
)
from .windows import SKIP_TOLERANCE_S, TimeWindow


MAX_PARALLEL_CHUNKS = 4
"""Trechos simultâneos: o teste de 4 trechos (S04E54, i5-13600K com 20 threads, 32 GB, RTX 3060 Ti) deu 3,6 vezes."""
# ponytail: número fixo de trechos, medido numa máquina de 20 threads e 32 GB; escolher pela CPU e pela RAM livres se a
# full rodar em máquina menor ou se o pico de memória somado dos trechos aparecer como problema.

MIN_CHUNK_S = 60.0
"""Duração mínima de um trecho: abaixo disso abrir processos e juntar arquivos custa mais do que paraleliza."""


class ChunkedRenderUnavailable(Exception):
    """Sinal interno de que os trechos não deram certo em nenhum modo e a full deve sair pelo render num processo só."""


@dataclass(frozen=True)
class Chunk:
    """Trecho `[start_s, end_s)` da timeline, com a vaga da grade em que começa; `end_s` `None` vai até o fim."""

    start_s: float
    end_s: float | None
    first_slot: int


def plan_chunks(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    max_chunks: int = MAX_PARALLEL_CHUNKS,
) -> tuple[Chunk, ...] | None:
    """Escolhe as emendas dos trechos, ou `None` quando a full deve sair num processo só.

    Emenda válida é o início de um segmento (corte) que não cai dentro de uma camada de imagem ou vídeo: uma camada que
    atravessa a emenda começaria no meio, e o quadro dela nesse instante dependeria da fase da fonte. Os trechos miram
    durações iguais (`duração / n`, com `n` limitado por `max_chunks` e por `MIN_CHUNK_S`) e cada alvo fica com a emenda
    válida mais próxima; emendas repetidas ou fora de ordem são descartadas, então podem sobrar menos trechos.
    """

    rate = timeline_frame_rate(document, validation)
    if rate is None or document["profile"].get("filter"):
        return None
    duration = float(validation["timeline"]["duration_seconds"])
    count = min(max_chunks, int(duration // MIN_CHUNK_S))
    if count < 2:
        return None
    media_layers = [
        (float(layer["start_s"]), float(layer["end_s"]))
        for layer in document["layers"]
        if layer["type"] in {"image", "video"}
    ]
    cuts = [
        float(item["start_s"])
        for item in validation["timeline"]["segments"][1:]
        if not any(start + SKIP_TOLERANCE_S < float(item["start_s"]) < end - SKIP_TOLERANCE_S for start, end in media_layers)
    ]
    if not cuts:
        return None
    seams: list[float] = []
    for index in range(1, count):
        target = duration * index / count
        seam = min(cuts, key=lambda cut: abs(cut - target))
        if (not seams or seam > seams[-1]) and seam < duration:
            seams.append(seam)
    if not seams:
        return None
    starts = [0.0, *seams]
    ends: list[float | None] = [*seams, None]
    return tuple(
        Chunk(start_s=start, end_s=end, first_slot=math.ceil(Fraction(str(start)) * rate))
        for start, end in zip(starts, ends)
    )


def render_full_in_chunks(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    layout: FullLayout,
    chunks: Sequence[Chunk],
    *,
    canvas_width: int,
    canvas_height: int,
    accel: str,
    quality: str,
    measure_gain: Callable[[], LoudnessGain | None],
    publish: Callable[[FullLayout, Path], Any],
) -> tuple[media.MediaMetadata, str, dict[str, Any], LoudnessGain | None]:
    """Renderiza e publica a full pelos trechos; devolve metadados, modo usado, `data.decode` e o ganho aplicado.

    `measure_gain` é chamado depois de os trechos começarem, para a medição de sonoridade (que pode levar minutos sem o
    cache da revisão) correr em paralelo com o vídeo. Levanta `ChunkedRenderUnavailable` quando nenhum modo de aceleração
    serve aos trechos ou quando o áudio do plano não pode sair pela passada única; o chamador então usa o render num
    processo só. Erros do áudio e da medição, e o prazo estourado, sobem como `CliError`.
    """

    rate = timeline_frame_rate(document, validation)
    if rate is None:
        raise ChunkedRenderUnavailable()
    expected_duration = float(validation["timeline"]["duration_seconds"])
    first_id = str(document["segments"][0]["video"]["source_id"])
    first_record = next(record for record in validation["sources"] if record["id"] == first_id)
    output_rate = float(first_record["video_frame_rate"])
    source_records = list(validation["sources"])
    silent = _without_audio(document)
    plan_has_audio = build_ffmpeg_graph(
        document, validation, canvas_width=canvas_width, canvas_height=canvas_height,
    ).has_audio
    _require_encoders(plan_has_audio)
    graphs = [
        build_ffmpeg_graph(
            silent, validation, canvas_width=canvas_width, canvas_height=canvas_height, windows=True,
            time_window=TimeWindow(chunk.start_s, chunk.end_s),
        )
        for chunk in chunks
    ]
    durations = [_chunk_duration(chunk, chunks, index, rate, expected_duration) for index, chunk in enumerate(chunks)]
    timeout_seconds = max(60.0, min(14_400.0, max(durations) * 8 + 30))

    temporaries: list[Path] = []
    scripts: list[Path] = []
    staging: Path | None = None
    try:
        outputs = [_create_staging_file(layout, "full-chunk") for _ in chunks]
        temporaries.extend(outputs)
        scripts.extend(_create_filter_script(layout, graph, "full-chunk") for graph in graphs)
        used_accel: str | None = None
        gain: LoudnessGain | None = None
        audio: Path | None = None
        for mode in _accel_modes(accel):
            commands = [
                _build_ffmpeg_arguments(
                    graph, source_records, output, filter_script=script, duration_seconds=duration,
                    frame_rate=output_rate, accel=mode, quality=quality, audio_bitrate=FULL_AUDIO_BITRATE,
                )
                for graph, output, script, duration in zip(graphs, outputs, scripts, durations)
            ]
            video = _VideoChunks(commands, timeout_seconds)
            video.start()
            try:
                if audio is None:
                    gain = measure_gain()
                    audio = _encode_audio(document, validation, layout, gain, plan_has_audio, temporaries)
            except BaseException:
                video.cancel()
                raise
            if video.wait():
                used_accel = mode
                break
        if used_accel is None:
            raise ChunkedRenderUnavailable()

        listing = _create_staging_file(layout, "full-chunks", ".txt")
        temporaries.append(listing)
        listing.write_text("".join(f"file '{_concat_path(output)}'\n" for output in outputs), encoding="utf-8")
        staging = _create_staging_file(layout, "full")
        try:
            _join(listing, audio, staging, expected_duration)
            metadata = _validate_rendered_preview(
                staging,
                expected_duration=expected_duration,
                expected_audio=plan_has_audio,
                canvas_width=canvas_width,
                canvas_height=canvas_height,
                max_dimension=None,
                artifact_name="full",
                aspect_ratio=str(validation["profile"]["aspect_ratio"]),
            )
        except CliError as error:
            # Junção recusada ou arquivo juntado fora do contrato (por exemplo, parâmetros do H.264 diferentes entre os
            # trechos): a full ainda pode sair num processo só. Falta de dependência não muda com o recuo e sobe.
            if error.code == "DEPENDENCY_MISSING":
                raise
            raise ChunkedRenderUnavailable() from error
        publish(layout, staging)
        staging = None
    finally:
        _cleanup_staging(staging)
        for path in temporaries:
            _cleanup_staging(path)
        for script in scripts:
            _cleanup_filter_script(script)
    return metadata, used_accel, _chunks_decode_summary(graphs, source_records), gain


def _chunk_duration(chunk: Chunk, chunks: Sequence[Chunk], index: int, rate: Fraction, total: float) -> float:
    """`-t` do trecho: as vagas até o início do próximo, ou o resto da timeline no último (como o `-t` da full)."""

    if chunk.end_s is None:
        return total - float(Fraction(chunk.first_slot) / rate)
    return float(Fraction(chunks[index + 1].first_slot - chunk.first_slot) / rate)


class _VideoChunks:
    """Os processos de vídeo dos trechos numa thread própria, para o áudio correr nesta ao mesmo tempo."""

    def __init__(self, commands: Sequence[Sequence[str]], timeout_seconds: float) -> None:
        self._commands = commands
        self._timeout_seconds = timeout_seconds
        self._cancel = threading.Event()
        self._codes: list[int] | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="editor-full-chunks", daemon=True)

    def _run(self) -> None:
        try:
            self._codes = process.run_tools_concurrently(
                "ffmpeg", self._commands, timeout_seconds=self._timeout_seconds, cancel=self._cancel,
            )
        except BaseException as error:  # noqa: BLE001 - repassado intacto por `wait`
            self._error = error

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        """Encerra os trechos (falha do áudio) e espera os processos saírem."""

        self._cancel.set()
        self._thread.join()

    def wait(self) -> bool:
        """`True` se todos os trechos terminaram bem; `False` se algum falhou (o modo seguinte é tentado).

        Prazo estourado é `RENDER_FAILED` sem nova tentativa, como no render único; executável ausente é
        `DEPENDENCY_MISSING`.
        """

        self._thread.join()
        if isinstance(self._error, process.ProcessExecutionError):
            if self._error.missing:
                raise _error("DEPENDENCY_MISSING", "FFmpeg não está disponível localmente.", EXIT_CODES["DEPENDENCY"])
            if self._error.timed_out:
                raise _error("RENDER_FAILED", "A renderização da full excedeu o tempo permitido.", EXIT_CODES["OPERATION"])
            return False
        if self._error is not None:
            raise self._error
        return self._codes is not None and all(code == 0 for code in self._codes)


def _encode_audio(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    layout: FullLayout,
    gain: LoudnessGain | None,
    plan_has_audio: bool,
    temporaries: list[Path],
) -> Path | None:
    """Áudio inteiro da timeline em AAC (`encoded_audio_arguments`), ou `None` num plano sem áudio.

    O mix gravado e o AAC entram em `temporaries` assim que existem, para saírem em qualquer desfecho. Se o grafo da full
    tem áudio e o mix gravado diz que não (ou o contrário), os dois caminhos discordam e a full volta ao render único.
    """

    if not plan_has_audio:
        return None
    mix = render_mix(document, validation, layout)
    if mix is None:
        raise ChunkedRenderUnavailable()
    temporaries.append(mix)
    encoded = _create_staging_file(layout, "full-audio")
    temporaries.append(encoded)
    _run_ffmpeg(
        encoded_audio_arguments(validation, mix, None if gain is None else gain.gain_db, encoded),
        float(validation["timeline"]["duration_seconds"]),
    )
    return encoded


def _join(listing: Path, audio: Path | None, staging: Path, duration: float) -> None:
    """Junta os trechos (e o áudio) sem recodificar num MP4 com `+faststart`."""

    arguments = ["-hide_banner", "-nostdin", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing)]
    if audio is not None:
        arguments.extend(["-i", str(audio)])
    arguments.extend(["-map", "0:v:0"])
    arguments.extend(["-map", "1:a:0"] if audio is not None else ["-an"])
    arguments.extend(["-c", "copy", "-map_metadata", "-1", "-movflags", "+faststart", "-y", str(staging)])
    _run_ffmpeg(arguments, duration)


def _run_ffmpeg(arguments: Sequence[str], duration: float) -> None:
    """Passada auxiliar (áudio, junção) com o prazo proporcional do render e erro seguro, sem stderr no envelope."""

    try:
        result = process.run_tool("ffmpeg", arguments, timeout_seconds=max(60.0, min(14_400.0, duration * 2 + 60)))
    except process.ProcessExecutionError as error:
        if error.missing:
            raise _error("DEPENDENCY_MISSING", "FFmpeg não está disponível localmente.", EXIT_CODES["DEPENDENCY"]) from error
        raise _error("RENDER_FAILED", "O FFmpeg não conseguiu renderizar a full.", EXIT_CODES["OPERATION"]) from error
    if result.returncode != 0:
        raise _error("RENDER_FAILED", "O FFmpeg não conseguiu renderizar a full.", EXIT_CODES["OPERATION"])


def _concat_path(path: Path) -> str:
    """Caminho absoluto para a lista do demuxer `concat`, com o apóstrofo escapado como a sintaxe dele pede.

    Os nomes são temporários criados aqui (`_create_staging_file`) dentro de `.tmp`; o escape cobre o caminho do trabalho.
    """

    return str(path.resolve()).replace("'", "'\\''")


def _chunks_decode_summary(graphs: Sequence[FfmpegGraph], source_records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """`data.decode` da full em trechos: janelas e entradas somadas dos trechos, fontes janeladas sem repetição."""

    summaries = [_decode_summary(graph, source_records) for graph in graphs]
    return {
        "windowed": any(summary["windowed"] for summary in summaries),
        "inputs": sum(int(summary["inputs"]) for summary in summaries),
        "sources": list(dict.fromkeys(source for summary in summaries for source in summary["sources"])),
        "chunks": len(graphs),
    }


__all__ = ["Chunk", "ChunkedRenderUnavailable", "MAX_PARALLEL_CHUNKS", "MIN_CHUNK_S", "plan_chunks", "render_full_in_chunks"]
