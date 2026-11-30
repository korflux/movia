"""`source normalize`: converte qualquer mídia que o FFmpeg decodifique numa fonte dentro do contrato (MEDIA-03).

Responsabilidade: a porta de entrada permissiva do editor. O render, a revisão e a aprovação continuam lendo só o
contrato fechado de `media.py` (é ele que garante a igualdade entre revisão, preview e full); este módulo aceita o
resto (MKV, WebM, AVI, VP9, AV1, ProRes, DNxHD, FLAC, Opus, HEIC, várias faixas de áudio, rotação, taxa variável,
pixel não quadrado) e publica uma cópia que o contrato aceita em `sources/derived/<id>.<ext>`, sem tocar o original.

Fluxo: valida trabalho, `source_id` e entrada (arquivo regular, sem link) -> sonda com FFprobe restrito ao protocolo
`file` -> recusa demuxers de lista (HLS, concat), que abririam outros arquivos ou a rede -> decide o tipo de saída ->
codifica em `.tmp` -> confere a cópia pela mesma `media.inspect_source` do plano -> publica a cópia e a receita
(`<id>.normalize.json`) por substituição atômica.

Decisões não óbvias:
- Vídeo de 8 bits vira H.264 CRF 12; 9 bits ou mais vira HEVC Main 10 CRF 12, para não perder a profundidade de
  cor (decisão 2 do plano aprovado em 2026-11-28). Vídeo com canal alfa vira ProRes 4444 com alfa em `.mov`, o único
  formato com transparência que o contrato aceita (MEDIA-02), então só serve a camada de vídeo.
- A rotação de exibição é gravada nos pixels (o decode do FFmpeg já gira) e a saída não leva matriz de exibição.
- A taxa de saída é sempre constante (`-fps_mode cfr`): a média da fonte encostada na grade comum mais próxima
  (23,976 a 60) quando está a menos de 1%, senão a própria média.
- Pixel não quadrado vira quadrado pela largura (`iw*sar`) e as dimensões são pares, exigência do 4:2:0.
- A saída fica sempre na faixa de TV; primárias, transferência e matriz da fonte são copiadas, então HDR continua
  marcado como HDR (o tone mapping não é feito aqui).
- O áudio vira AAC 320k a 48 kHz (estéreo no máximo) junto do vídeo, ou WAV PCM de 16 bits a 48 kHz quando a fonte
  é só áudio. Imagem estática vira PNG (`rgba` com alfa, `rgb24` sem).

ponytail: só CPU (libx264, libx265, prores_ks); usar NVENC quando normalizar fonte longa em 4K pesar no fluxo.
ponytail: a receita guarda nome, tamanho e `mtime_ns` da entrada, sem SHA-256 (caro em 64 GiB); calcular o hash se
uma reprodução exata do derivado for exigida.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import media, process
from .contracts import CliError, EXIT_CODES
from .workdir import (
    _ensure_directory,
    _lexists,
    has_reparse_ancestor,
    is_regular_path,
    resolve_source_path,
    validate_source_id,
    validate_workdir,
)

DERIVED_DIRECTORY = Path("sources") / "derived"
RECIPE_SUFFIX = ".normalize.json"
# Demuxers que leem uma lista de outros arquivos ou URLs (playlist, concatenação, sessão de rede). Com eles um arquivo
# "de mídia" faria o FFmpeg abrir caminhos e endereços que o usuário não escolheu; `-protocol_whitelist file` já fecha
# a rede, e esta recusa fecha a leitura indireta de outros arquivos locais.
REFUSED_DEMUXERS = frozenset({"hls", "applehttp", "concat", "ffconcat", "sdp", "rtp", "rtsp", "tee", "dash"})
PROTOCOL_WHITELIST = "file"
VIDEO_CRF = "12"
AUDIO_BITRATE = "320k"
OUTPUT_SAMPLE_RATE = "48000"
MAX_OUTPUT_CHANNELS = 2
# Grade de taxas comuns para a saída de taxa constante; a média da fonte encosta na mais próxima a menos de 1%.
COMMON_FRAME_RATES = tuple(
    Fraction(value) for value in ("24000/1001", "24", "25", "30000/1001", "30", "48", "50", "60000/1001", "60")
)
FRAME_RATE_SNAP_TOLERANCE = 0.01
# Codecs de imagem estática reconhecidos quando o arquivo tem um único quadro e nenhuma duração útil.
STILL_IMAGE_CODECS = frozenset({"png", "mjpeg", "webp", "bmp", "tiff", "hevc", "av1", "gif", "jpeg2000", "jpegxl"})
STILL_IMAGE_FORMAT_HINTS = ("image2", "_pipe", "heif", "webp")
ALPHA_PIXEL_FORMAT_MARKERS = ("yuva", "rgba", "bgra", "argb", "abgr", "gbrap", "ya8", "ya16", "pal8")
PROBE_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class _Probe:
    """O que a decisão de saída precisa da sonda: streams escolhidos, duração e formato."""

    format_names: frozenset[str]
    duration_seconds: float | None
    video: dict[str, Any] | None
    audio: dict[str, Any] | None
    audio_count: int


def _error(code: str, message: str, exit_code: int = EXIT_CODES["MEDIA"]) -> CliError:
    """Erro público estável, sem repassar caminho nem saída bruta do FFmpeg."""

    return CliError(code=code, message=message, exit_code=exit_code)


def _run(tool: str, arguments: list[str], timeout_seconds: float) -> process.subprocess.CompletedProcess[str]:
    """Roda FFprobe ou FFmpeg por argumentos estruturados e traduz ausência e timeout em erro público."""

    try:
        return process.run_tool(tool, arguments, timeout_seconds=timeout_seconds)
    except process.ProcessExecutionError as error:
        if error.missing:
            raise _error("DEPENDENCY_MISSING", f"{tool} não está disponível localmente.", EXIT_CODES["DEPENDENCY"]) from error
        if error.timed_out:
            raise _error("NORMALIZE_TIMEOUT", "A conversão da fonte excedeu o tempo limite.", EXIT_CODES["OPERATION"]) from error
        raise _error("NORMALIZE_FAILED", "Não foi possível converter a fonte.", EXIT_CODES["OPERATION"]) from error


def _probe(path: Path, audio_stream: int) -> _Probe:
    """Sonda a entrada só pelo protocolo `file` e escolhe o primeiro vídeo real e a faixa de áudio pedida."""

    result = _run("ffprobe", [
        "-v", "error", "-protocol_whitelist", PROTOCOL_WHITELIST, "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ], PROBE_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise _error("MEDIA_PROBE_FAILED", "O FFmpeg não reconhece este arquivo como mídia.")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise _error("MEDIA_PROBE_FAILED", "Os metadados da fonte são inválidos.") from error
    format_data = payload.get("format") if isinstance(payload, dict) else None
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(format_data, dict) or not isinstance(streams, list):
        raise _error("MEDIA_PROBE_FAILED", "Os metadados da fonte são inválidos.")
    format_names = frozenset(
        item.strip().lower() for item in str(format_data.get("format_name", "")).split(",") if item.strip()
    )
    if format_names & REFUSED_DEMUXERS:
        raise _error("MEDIA_UNSUPPORTED", "Listas de reprodução e de concatenação não são aceitas como fonte.")
    typed = [item for item in streams if isinstance(item, dict)]
    videos = [
        item for item in typed
        if item.get("codec_type") == "video"
        and not (isinstance(item.get("disposition"), dict) and item["disposition"].get("attached_pic") == 1)
    ]
    audios = [item for item in typed if item.get("codec_type") == "audio"]
    if not videos and not audios:
        raise _error("MEDIA_UNSUPPORTED", "O arquivo não contém vídeo nem áudio.")
    if audios and not 0 <= audio_stream < len(audios):
        raise _error("ARGUMENT_INVALID", "A faixa de áudio pedida não existe na fonte.", EXIT_CODES["ARGUMENT"])
    if not audios and audio_stream != 0:
        raise _error("ARGUMENT_INVALID", "A fonte não tem faixa de áudio.", EXIT_CODES["ARGUMENT"])
    duration = media._parse_duration(format_data.get("duration"))
    if duration is None:
        for item in (*videos[:1], *audios[audio_stream:audio_stream + 1]):
            duration = media._stream_duration(item)
            if duration is not None:
                break
    return _Probe(
        format_names=format_names,
        duration_seconds=duration,
        video=videos[0] if videos else None,
        audio=audios[audio_stream] if audios else None,
        audio_count=len(audios),
    )


def _is_still_image(probe: _Probe) -> bool:
    """Imagem estática: um vídeo de imagem sem áudio, num demuxer de imagem ou com um único quadro."""

    video = probe.video
    if video is None or probe.audio is not None:
        return False
    codec = str(video.get("codec_name", "")).lower()
    image_demuxer = any(hint in name for name in probe.format_names for hint in STILL_IMAGE_FORMAT_HINTS)
    single_frame = str(video.get("nb_frames", "")) == "1"
    return codec in STILL_IMAGE_CODECS and (image_demuxer or single_frame)


def _has_alpha(video: dict[str, Any]) -> bool:
    """Formato de pixel com canal alfa (o paletado `pal8` pode carregar transparência e é tratado como alfa)."""

    pixel_format = str(video.get("pix_fmt", "")).lower()
    return any(marker in pixel_format for marker in ALPHA_PIXEL_FORMAT_MARKERS)


def _bit_depth(video: dict[str, Any]) -> int:
    """Profundidade de cor do vídeo: `bits_per_raw_sample` ou o sufixo do formato de pixel (`p10`, `p12`); padrão 8."""

    try:
        bits = int(video.get("bits_per_raw_sample"))
        if bits > 0:
            return bits
    except (TypeError, ValueError):
        pass
    pixel_format = str(video.get("pix_fmt", "")).lower()
    for depth in (16, 14, 12, 10, 9):
        if f"p{depth}" in pixel_format or pixel_format.endswith(f"{depth}le") or pixel_format.endswith(f"{depth}be"):
            return depth
    return 8


def _output_frame_rate(video: dict[str, Any]) -> Fraction:
    """Taxa constante da saída: a média da fonte encostada na grade comum a menos de 1%, ou a própria média."""

    rate = media._parse_frame_rate_ratio(str(video.get("avg_frame_rate", "")))
    if rate is None:
        rate = media._parse_frame_rate_ratio(str(video.get("r_frame_rate", "")))
    if rate is None or not math.isfinite(float(rate)) or float(rate) <= 0 or float(rate) > 240:
        raise _error("MEDIA_UNSUPPORTED", "A taxa de quadros da fonte não pôde ser determinada.")
    nearest = min(COMMON_FRAME_RATES, key=lambda item: abs(float(item) - float(rate)))
    if abs(float(nearest) - float(rate)) / float(nearest) < FRAME_RATE_SNAP_TOLERANCE:
        return nearest
    return rate.limit_denominator(1001)


def _color_arguments(video: dict[str, Any]) -> list[str]:
    """Copia primárias, transferência e matriz marcadas na fonte e fixa a faixa de TV da saída."""

    arguments = ["-color_range", "tv"]
    for key, option in (("color_primaries", "-color_primaries"), ("color_transfer", "-color_trc"),
                        ("color_space", "-colorspace")):
        value = media._color_field(video, key)
        # Só valores do alfabeto do FFmpeg (letras, números, hífen e sublinhado) viram argumento.
        if value is not None and value.replace("-", "").replace("_", "").isalnum():
            arguments += [option, value]
    return arguments


def _plan_output(probe: _Probe) -> tuple[str, str, list[str]]:
    """Decide tipo, extensão e os argumentos de saída (mapas, filtros e codecs) da cópia normalizada."""

    common = ["-map_metadata", "-1", "-map_chapters", "-1", "-dn", "-sn"]
    audio_map = ["-map", f"0:{probe.audio['index']}"] if probe.audio is not None else []
    if probe.video is None:
        channels = min(int(probe.audio.get("channels") or MAX_OUTPUT_CHANNELS), MAX_OUTPUT_CHANNELS)
        return "audio", ".wav", [
            *common, *audio_map, "-vn", "-c:a", "pcm_s16le", "-ar", OUTPUT_SAMPLE_RATE, "-ac", str(channels),
        ]
    video_map = ["-map", f"0:{probe.video['index']}"]
    # Pixel quadrado pela largura e dimensões pares (4:2:0), depois da rotação que o decode já aplicou.
    geometry = "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2:flags=lanczos,setsar=1"
    alpha = _has_alpha(probe.video)
    if _is_still_image(probe):
        return "image", ".png", [
            *common, *video_map, "-vf", geometry.replace("trunc(iw*sar/2)*2:trunc(ih/2)*2", "iw*sar:ih"),
            "-frames:v", "1", "-c:v", "png", "-pix_fmt", "rgba" if alpha else "rgb24",
        ]
    rate = _output_frame_rate(probe.video)
    timing = ["-fps_mode", "cfr", "-r", f"{rate.numerator}/{rate.denominator}"]
    audio_codec = []
    if probe.audio is not None:
        channels = min(int(probe.audio.get("channels") or MAX_OUTPUT_CHANNELS), MAX_OUTPUT_CHANNELS)
        audio_codec = ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", OUTPUT_SAMPLE_RATE, "-ac", str(channels)]
    if alpha:
        # Camada com transparência (MEDIA-02): ProRes 4444 com alfa; o áudio sai junto em AAC só se existir.
        return "video", ".mov", [
            *common, *video_map, *audio_map, "-vf", geometry, *timing,
            "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", "-vendor", "apl0",
            *audio_codec, "-metadata:s:v:0", "rotate=0",
        ]
    if _bit_depth(probe.video) > 8:
        video_codec = ["-c:v", "libx265", "-preset", "medium", "-crf", VIDEO_CRF, "-pix_fmt", "yuv420p10le",
                       "-profile:v", "main10", "-tag:v", "hvc1", "-x265-params", "log-level=error"]
    else:
        video_codec = ["-c:v", "libx264", "-preset", "medium", "-crf", VIDEO_CRF, "-pix_fmt", "yuv420p"]
    return "video", ".mp4", [
        *common, *video_map, *audio_map, "-vf", geometry, *timing, *video_codec, *_color_arguments(probe.video),
        *audio_codec, "-metadata:s:v:0", "rotate=0", "-movflags", "+faststart",
    ]


def _timeout_seconds(duration_seconds: float | None) -> float:
    """Prazo proporcional à duração (codificação CRF 12 na CPU), com piso de 2 min e teto de 12 h."""

    return max(120.0, min(43_200.0, (duration_seconds or 0.0) * 10 + 120))


def _ffmpeg_version() -> str | None:
    """Primeira linha de `ffmpeg -version` para a receita; ausente se a ferramenta não responder."""

    try:
        result = process.run_tool("ffmpeg", ["-version"], timeout_seconds=15)
    except process.ProcessExecutionError:
        return None
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    return lines[0].strip()[:200] if lines else None


def _publish(staging: Path, destination: Path, recipe: Path, recipe_payload: bytes, temporary: Path) -> None:
    """Publica cópia e receita por substituição atômica; destino linkado ou irregular é recusado sem escrever."""

    for target in (destination, recipe):
        if _lexists(target) and (not is_regular_path(target) or has_reparse_ancestor(target.parent)):
            raise _error("OUTPUT_INVALID", "O destino da fonte normalizada não é um arquivo regular.", EXIT_CODES["STATE"])
    descriptor, raw = tempfile.mkstemp(prefix=".normalize-recipe-", suffix=".tmp", dir=temporary)
    recipe_staging = Path(raw)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(recipe_payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, destination)
        os.replace(recipe_staging, recipe)
    except OSError as error:
        raise _error("OUTPUT_PUBLISH_FAILED", "Não foi possível publicar a fonte normalizada.", EXIT_CODES["OPERATION"]) from error
    finally:
        for leftover in (staging, recipe_staging):
            if _lexists(leftover):
                try:
                    leftover.unlink()
                except OSError:
                    pass


def normalize_source(workdir: str | Path, input_path: str | Path, source_id: str, *, audio_stream: int = 0) -> dict[str, Any]:
    """Converte a entrada numa fonte do contrato em `sources/derived/<id>.<ext>` e devolve o registro da cópia.

    `audio_stream` escolhe a faixa de áudio entre as da fonte (0 é a primeira), para gravações com várias faixas.
    A cópia é conferida por `media.inspect_source` antes de publicar: uma saída que o plano recusaria nunca é publicada.
    """

    root = validate_workdir(workdir)
    safe_id = validate_source_id(source_id)
    source = resolve_source_path(input_path)
    try:
        size_bytes = source.stat().st_size
        mtime_ns = source.stat().st_mtime_ns
    except OSError as error:
        raise _error("SOURCE_INVALID", "Não foi possível ler a fonte.") from error
    if size_bytes > media.MAX_SOURCE_SIZE_BYTES:
        raise _error("MEDIA_LIMIT_EXCEEDED", "A fonte excede o limite de tamanho permitido.")
    probe = _probe(source, audio_stream)
    if probe.duration_seconds is not None and probe.duration_seconds > media.MAX_SOURCE_DURATION_SECONDS:
        raise _error("MEDIA_LIMIT_EXCEEDED", "A fonte excede o limite de duração permitido.")
    if probe.video is not None and max(
        media._parse_positive_int(probe.video.get("width")) or 0,
        media._parse_positive_int(probe.video.get("height")) or 0,
    ) > media.MAX_VIDEO_DIMENSION:
        raise _error("MEDIA_LIMIT_EXCEEDED", "O vídeo da fonte excede o limite de dimensão permitido.")
    kind, extension, output_arguments = _plan_output(probe)

    directory = root / DERIVED_DIRECTORY
    temporary = root / ".tmp"
    for folder in (root / "sources", directory, temporary):
        if _lexists(folder) and not is_regular_path(folder, directory=True):
            raise _error("OUTPUT_INVALID", "A pasta das fontes derivadas não é uma pasta regular.", EXIT_CODES["STATE"])
        _ensure_directory(folder)
    if has_reparse_ancestor(directory):
        raise _error("OUTPUT_INVALID", "A pasta das fontes derivadas não é uma pasta regular.", EXIT_CODES["STATE"])
    destination = directory / f"{safe_id}{extension}"
    recipe = directory / f"{safe_id}{RECIPE_SUFFIX}"
    if os.path.normcase(os.fspath(destination)) == os.path.normcase(os.fspath(source)):
        raise _error("OUTPUT_INVALID", "A fonte não pode coincidir com o destino da cópia normalizada.", EXIT_CODES["STATE"])

    descriptor, raw = tempfile.mkstemp(prefix=f".normalize-{safe_id}-", suffix=extension, dir=temporary)
    os.close(descriptor)
    staging = Path(raw)
    try:
        arguments = [
            "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-protocol_whitelist", PROTOCOL_WHITELIST, "-i", str(source), *output_arguments, str(staging),
        ]
        result = _run("ffmpeg", arguments, _timeout_seconds(probe.duration_seconds))
        if result.returncode != 0 or not is_regular_path(staging) or staging.stat().st_size == 0:
            raise _error("NORMALIZE_FAILED", "Não foi possível converter a fonte.", EXIT_CODES["OPERATION"])
        try:
            checked = media.inspect_source(
                staging, require_audio=False, require_video=False,
                allow_image=kind == "image", allow_alpha_layer=kind == "video" and extension == ".mov",
            )
        except CliError as error:
            if error.code == "DEPENDENCY_MISSING":
                raise
            raise _error("NORMALIZE_FAILED", "A cópia convertida não ficou dentro do contrato.", EXIT_CODES["OPERATION"]) from error
        relative = (DERIVED_DIRECTORY / destination.name).as_posix()
        record = {
            "source_id": safe_id,
            "kind": kind,
            "path": relative,
            "container": checked.container,
            "video_codec": checked.video_codec,
            "audio_codec": checked.audio_codec,
            "duration_seconds": round(checked.duration_seconds, 6) if checked.duration_seconds is not None else None,
            "size_bytes": checked.size_bytes,
            "video_width": checked.video_width,
            "video_height": checked.video_height,
            "video_frame_rate": round(checked.video_frame_rate, 6) if checked.video_frame_rate is not None else None,
            "video_alpha": checked.video_alpha,
            "hdr": checked.hdr,
            "rotation_applied": media._video_rotation(probe.video) if probe.video is not None else 0,
            "audio_stream": audio_stream if probe.audio is not None else None,
            "audio_streams_in_input": probe.audio_count,
            "recipe": (DERIVED_DIRECTORY / recipe.name).as_posix(),
        }
        recipe_payload = (json.dumps({
            "recipe_version": 1,
            "tool": "editor source normalize",
            # Só o nome do arquivo de entrada: a receita não grava caminhos absolutos do usuário.
            "input": {"name": source.name, "size_bytes": size_bytes, "mtime_ns": mtime_ns},
            "ffmpeg_output_arguments": output_arguments,
            "ffmpeg_version": _ffmpeg_version(),
            "output": record,
        }, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _publish(staging, destination, recipe, recipe_payload, temporary)
    finally:
        if _lexists(staging):
            try:
                staging.unlink()
            except OSError:
                pass
    return record
