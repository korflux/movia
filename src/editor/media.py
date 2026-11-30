"""Inspeção e validação comum das fontes locais de mídia."""

from __future__ import annotations

import json
import math
import os
from fractions import Fraction
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import process
from .contracts import CliError, EXIT_CODES
from .integrity.hashes import sha256_file as _sha256_file
from .workdir import resolve_source_path


# Tetos de ingestão das fontes audiovisuais (decisão 4 do plano aprovado em 2026-11-28): 64 GiB e 4 h cobrem
# gravações longas de tela e de podcast em alta taxa; acima disso a fonte é recusada antes de qualquer decode.
# A duração máxima também é o teto da timeline (`plan/validation.MAX_TIMELINE_DURATION_SECONDS`).
MAX_SOURCE_SIZE_BYTES = 64 * 1024**3
MAX_SOURCE_DURATION_SECONDS = 14_400
MAX_IMAGE_SIZE_BYTES = 100 * 1024**2
MAX_IMAGE_DIMENSION = 8_192
# Teto por lado do vídeo de uma fonte audiovisual (largura e altura, em qualquer orientação). Cobre o 8K
# DCI (8192x4320), o maior quadro de câmera que H.264 e HEVC entregam na prática, e recusa na borda um
# cabeçalho forjado (16384x16384, por exemplo) antes de qualquer decode, escala ou proxy alocar quadros.
MAX_VIDEO_DIMENSION = 8_192
# Os tetos acima valem assim: tamanho, duração e dimensão do vídeo para as fontes audiovisuais; tamanho e
# dimensão para imagens. Artefatos renderizados (preview e full) não herdam os tetos de fonte.
# Extensões audiovisuais (vídeo com ou sem áudio). `.mp4` e `.mov` compartilham o demuxer `mov` do
# FFmpeg: o `format_name` de ambos é `mov,mp4,m4a,3gp,3g2,mj2`, e `_validate_probe_payload` exige que
# o nome da extensão conste nele, então `.mov` e `.mp4` aceitam o mesmo conteúdo.
VIDEO_SOURCE_EXTENSIONS = (".mp4", ".mov")
SUPPORTED_SOURCE_EXTENSIONS = {*VIDEO_SOURCE_EXTENSIONS, ".mp3", ".wav"}
# O plano trata áudio como fonte somente de áudio, embora a análise genérica aceite MP4 audiovisual.
PLAN_AUDIO_SOURCE_EXTENSIONS = frozenset({".mp3", ".wav"})
# Codec de áudio aceito por extensão; fonte única da validação e de `capabilities.formats`.
SOURCE_AUDIO_CODECS = {
    ".mp4": frozenset({"aac"}),
    ".mov": frozenset({"aac"}),
    ".mp3": frozenset({"mp3"}),
    ".wav": frozenset({"pcm_s16le"}),
}
# Codecs de vídeo das fontes audiovisuais. `h264` não tem restrição de perfil nem de formato de pixel
# (contrato anterior à T8 da phase 5); `hevc` só aceita o que `HEVC_PROFILES` e `HEVC_PIXEL_FORMATS`
# listam, o que deixa 4:2:2, 4:4:4, 12 bits e as extensões de alcance (rext) fora.
# Fonte HDR (HLG ou PQ, primárias BT.2020) é detectada aqui (`hdr`) e recebe tone mapping no grafo desde a 2.17.0
# (`render/ffmpeg_graph._tonemap_filters`, `profile.hdr_tonemap`); sem ele, `plan/validation.hdr_warnings` avisa.
SOURCE_VIDEO_CODECS = ("h264", "hevc")
HEVC_PROFILES = ("Main", "Main 10")
# `yuvj420p` é o `yuv420p` de faixa cheia (câmeras que gravam HEVC Main em `pc`): aceito como as demais, e o grafo o
# leva à faixa de TV na saída (phase 21, `render/ffmpeg_graph.py`).
HEVC_PIXEL_FORMATS = ("yuv420p", "yuv420p10le", "yuvj420p")
# Cor da fonte (phase 21). O FFprobe usa "unknown" ou omite o campo quando o arquivo não marca a cor; aqui isso vira
# `None` e o grafo trata a fonte sem marcação como BT.709. HDR é a transferência PQ (`smpte2084`) ou HLG
# (`arib-std-b67`), as primárias BT.2020 ou side data de HDR (mastering display, content light level) e Dolby Vision.
HDR_COLOR_TRANSFERS = ("smpte2084", "arib-std-b67")
HDR_COLOR_PRIMARIES = ("bt2020",)
HDR_SIDE_DATA_TYPES = ("mastering display metadata", "content light level metadata")
DOLBY_VISION_SIDE_DATA_PREFIX = "dovi"
FULL_RANGE = "pc"
LIMITED_RANGE = "tv"
# Vídeo com transparência (MEDIA-02): ProRes 4444 ou 4444 XQ com canal alfa, em `.mov`, aceito só quando quem
# inspeciona pede (`allow_alpha_layer`). O plano o libera nas fontes `kind: "video"` e depois o restringe à camada
# `type: "video"` (nunca vídeo-base de segmento): é o formato dos gráficos animados (lower thirds, vinhetas,
# transições) renderizados fora do editor. O grafo da camada já converte para `rgba` antes de escalar e sobrepor,
# então o alfa chega ao `overlay`; o resto da saída continua `yuv420p` de 8 bits.
ALPHA_LAYER_VIDEO_CODECS = ("prores",)
ALPHA_LAYER_PRORES_PROFILES = ("4444", "4444 XQ")
ALPHA_LAYER_PIXEL_FORMATS = ("yuva444p10le", "yuva444p12le")
ALPHA_LAYER_EXTENSIONS = (".mov",)
# Toda saída renderizada, proxy e PNG de frame é de 8 bits `yuv420p`/`rgb24`, qualquer que seja a fonte.
OUTPUT_PIXEL_FORMAT = "yuv420p"
# Streams que a validação ignora quando não são o de vídeo ou o de áudio selecionado: trilhas de dados
# (`codec_type: data`, como o timecode `tmcd` e a telemetria das câmeras) e miniatura anexada
# (`disposition.attached_pic`). Legenda, `attachment` e qualquer outro tipo continuam recusados.
IGNORED_STREAM_CODEC_TYPES = ("data",)
ATTACHED_PICTURE_DISPOSITION = "attached_pic"
IGNORED_STREAM_DISPOSITIONS = (ATTACHED_PICTURE_DISPOSITION,)
# Demuxers aceitos e codec exigido por extensão de imagem. O FFprobe sonda a mesma imagem pelo demuxer próprio
# (`*_pipe`) ou pelo genérico `image2` conforme o arquivo (JPEG/JFIF comum, como as fotos do WhatsApp, sai como
# `image2`); o codec do stream é o que prende o conteúdo à extensão.
IMAGE_DEMUXERS_GENERIC = ("image2",)
IMAGE_FORMATS = {
    ".png": (("png_pipe", *IMAGE_DEMUXERS_GENERIC), "png"),
    ".jpg": (("jpeg_pipe", *IMAGE_DEMUXERS_GENERIC), "mjpeg"),
    ".jpeg": (("jpeg_pipe", *IMAGE_DEMUXERS_GENERIC), "mjpeg"),
    ".webp": (("webp_pipe", *IMAGE_DEMUXERS_GENERIC), "webp"),
}


@dataclass(frozen=True)
class MediaMetadata:
    """Metadados validados necessários para operações locais de mídia."""

    path: Path
    container: str
    audio_codec: str | None
    video_codec: str | None
    duration_seconds: float | None
    size_bytes: int
    sample_rate: int | None
    channels: int | None
    video_width: int | None = None
    video_height: int | None = None
    video_frame_rate: float | None = None
    video_frame_rate_ratio: Fraction | None = None
    video_frame_rate_invalid: bool = False
    # Verdadeiro só para ProRes 4444 com alfa aceito por `allow_alpha_layer` (MEDIA-02).
    video_alpha: bool = False
    # Cor do vídeo marcada no arquivo (phase 21); `None` quando o arquivo não a marca. `color_range` já resolve
    # `yuvj*` para `pc`. `hdr` e `dolby_vision` vêm de `_video_color` e, para HEVC sem transferência nem primárias marcadas, da leitura do
    # primeiro quadro (`_with_frame_hdr`).
    color_space: str | None = None
    color_transfer: str | None = None
    color_primaries: str | None = None
    color_range: str | None = None
    hdr: bool = False
    dolby_vision: bool = False
    # Rotação de exibição gravada no arquivo (matriz de exibição ou tag `rotate`), em graus anti-horários de 0 a 359.
    # Informativa: o decode do FFmpeg já gira os quadros (autorotate, também com `-hwaccel cuda`), e `video_width` e
    # `video_height` acima são as dimensões EXIBIDAS (trocadas em 90 e 270), que é o que o grafo recebe.
    rotation: int = 0
    # Taxa de quadros provavelmente variável (2.17.0): a taxa nominal (`r_frame_rate`) e a média (`avg_frame_rate`) do
    # FFprobe diferem em mais de `VFR_RATE_TOLERANCE`. O grafo usa a média como taxa constante; o aviso `SOURCE_VFR`
    # recomenda `source normalize` para cortes na grade e sincronia confiáveis.
    variable_frame_rate: bool = False


def _error(code: str, message: str, exit_code: int = EXIT_CODES["MEDIA"]) -> CliError:
    """Cria mensagens públicas estáveis sem repassar saída bruta do FFmpeg."""

    return CliError(code=code, message=message, exit_code=exit_code)


def _parse_duration(value: Any) -> float | None:
    """Converte duração do ffprobe e rejeita valores ausentes, infinitos ou negativos."""

    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _stream_duration(stream: dict[str, Any]) -> float | None:
    """Obtém a duração do stream como fallback quando o contêiner não a informa."""

    return _parse_duration(stream.get("duration"))


def _parse_positive_int(value: Any) -> int | None:
    """Converte uma dimensão FFprobe positiva sem transformar metadado inválido em zero."""

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_frame_rate(value: Any) -> float | None:
    """Converte uma razão de frames do FFprobe para um número finito positivo."""

    try:
        numerator, denominator = str(value).split("/", 1)
        rate = float(numerator) / float(denominator)
    except (AttributeError, ValueError, ZeroDivisionError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


def _parse_frame_rate_ratio(value: Any) -> Fraction | None:
    """Preserva somente razoes positivas inteiras recebidas do FFprobe, sem aproximacao."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        numerator, denominator = value.split("/")
        if not numerator.isascii() or not numerator.isdecimal() or not denominator.isascii() or not denominator.isdecimal():
            return None
        ratio = Fraction(int(numerator), int(denominator))
    except (ValueError, ZeroDivisionError):
        return None
    return ratio if ratio > 0 else None


def _is_attached_picture(stream: dict[str, Any]) -> bool:
    """Indica se o stream é miniatura anexada (`disposition.attached_pic == 1`), que o FFmpeg conta como vídeo."""

    disposition = stream.get("disposition")
    return isinstance(disposition, dict) and disposition.get(ATTACHED_PICTURE_DISPOSITION) == 1


def _hevc_is_supported(stream: dict[str, Any]) -> bool:
    """Confere perfil (Main, Main 10) e formato de pixel (`yuv420p`, `yuv420p10le`) do HEVC.

    Allowlist fechada: perfil ausente ou desconhecido, 4:2:2, 4:4:4, 12 bits e rext não passam.
    Os valores vêm só do FFprobe e a mensagem pública do chamador nunca os repete.
    """

    profile = str(stream.get("profile", "")).strip().lower()
    pixel_format = str(stream.get("pix_fmt", "")).strip().lower()
    return (
        profile in {item.lower() for item in HEVC_PROFILES}
        and pixel_format in HEVC_PIXEL_FORMATS
    )


def _color_field(stream: dict[str, Any], key: str) -> str | None:
    """Campo de cor do FFprobe em minúsculas; ausente, vazio, `unknown` ou `unspecified` valem `None`."""

    value = str(stream.get(key, "")).strip().lower()
    return None if value in {"", "unknown", "unspecified"} else value


def _side_data_types(container: Any) -> list[str]:
    """Tipos de side data (`side_data_list[].side_data_type`) de um stream ou quadro do FFprobe, em minúsculas."""

    items = container.get("side_data_list") if isinstance(container, dict) else None
    if not isinstance(items, list):
        return []
    return [str(item.get("side_data_type", "")).strip().lower() for item in items if isinstance(item, dict)]


def _video_color(stream: dict[str, Any]) -> dict[str, Any]:
    """Cor do stream de vídeo: os quatro campos marcados, `hdr` e `dolby_vision` (side data do próprio stream).

    A faixa vem de `color_range` e, sem ele, do formato de pixel `yuvj*` (faixa cheia por definição). `hdr` junta a
    transferência HDR, as primárias BT.2020, o side data de HDR do stream e o Dolby Vision; o side data estático que só
    aparece nos quadros é somado depois por `_with_frame_hdr`.
    """

    color_range = _color_field(stream, "color_range")
    if color_range is None and str(stream.get("pix_fmt", "")).lower().startswith("yuvj"):
        color_range = FULL_RANGE
    transfer = _color_field(stream, "color_transfer")
    primaries = _color_field(stream, "color_primaries")
    side_data = _side_data_types(stream)
    dolby_vision = any(item.startswith(DOLBY_VISION_SIDE_DATA_PREFIX) for item in side_data)
    hdr = (
        transfer in HDR_COLOR_TRANSFERS
        or primaries in HDR_COLOR_PRIMARIES
        or any(item in HDR_SIDE_DATA_TYPES for item in side_data)
        or dolby_vision
    )
    return {
        "color_space": _color_field(stream, "color_space"),
        "color_transfer": transfer,
        "color_primaries": primaries,
        "color_range": color_range,
        "hdr": hdr,
        "dolby_vision": dolby_vision,
    }


VFR_RATE_TOLERANCE = 0.01
"""Diferença relativa entre a taxa nominal e a média acima da qual a fonte é tratada como de taxa variável. Celulares
gravam com taxa nominal de 30 ou 120 e média como 29,4; arquivos de taxa constante têm as duas iguais."""


def _is_variable_frame_rate(stream: dict[str, Any]) -> bool:
    """Taxa variável provável: `r_frame_rate` e `avg_frame_rate` válidas e diferentes além de `VFR_RATE_TOLERANCE`.

    ponytail: é a heurística do FFprobe, sem contar pacotes: pega a fonte que muda de taxa (a média se afasta da nominal),
    não a de quadros com tempos irregulares em torno da nominal (a média continua igual); contar pelo índice de pacotes
    da revisão (`render/live.build_packet_index`) se esse caso aparecer em material real.
    """

    nominal = _parse_frame_rate(stream.get("r_frame_rate"))
    average = _parse_frame_rate(stream.get("avg_frame_rate"))
    if nominal is None or average is None:
        return False
    return abs(nominal - average) / average > VFR_RATE_TOLERANCE


QUARTER_TURN_ROTATIONS = (90, 270)
"""Rotações que trocam largura e altura do quadro exibido. O autorotate do FFmpeg só gira múltiplos de 90 graus; em
outro ângulo a matriz é ignorada no decode e as dimensões gravadas continuam valendo."""


def _video_rotation(stream: dict[str, Any]) -> int:
    """Rotação de exibição do stream em graus de 0 a 359: matriz de exibição (`side_data_list[].rotation`) ou tag `rotate`.

    Valor ausente, não numérico ou não finito vale 0 (sem rotação), para metadado ruim nunca recusar a fonte.
    """

    value: Any = None
    items = stream.get("side_data_list")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and "rotation" in item:
                value = item["rotation"]
                break
    if value is None:
        tags = stream.get("tags")
        value = tags.get("rotate") if isinstance(tags, dict) else None
    try:
        degrees = float(value)
    except (TypeError, ValueError):
        return 0
    return int(round(degrees)) % 360 if math.isfinite(degrees) else 0


def _alpha_prores_is_supported(stream: dict[str, Any]) -> bool:
    """Confere perfil (4444, 4444 XQ) e formato de pixel com alfa (`yuva444p10le`, `yuva444p12le`) do ProRes.

    Allowlist fechada como a do HEVC: ProRes 422 (sem alfa) e 4444 sem canal alfa não passam.
    """

    profile = str(stream.get("profile", "")).strip().lower()
    pixel_format = str(stream.get("pix_fmt", "")).strip().lower()
    return (
        profile in {item.lower() for item in ALPHA_LAYER_PRORES_PROFILES}
        and pixel_format in ALPHA_LAYER_PIXEL_FORMATS
    )


def _map_process_error(error: process.ProcessExecutionError) -> CliError:
    """Converte falha interna de processo em erro seguro da borda de mídia."""

    if error.missing:
        return _error(
            "DEPENDENCY_MISSING",
            "FFprobe não está disponível localmente.",
            EXIT_CODES["DEPENDENCY"],
        )
    return _error(
        "MEDIA_PROBE_FAILED",
        "Não foi possível inspecionar a fonte de mídia.",
    )


def _validate_probe_payload(
    path: Path,
    size_bytes: int,
    payload: dict[str, Any],
    *,
    require_audio: bool,
    require_video: bool,
    enforce_source_limits: bool,
    allow_alpha_layer: bool = False,
) -> MediaMetadata:
    """Valida metadados comuns e aplica limites somente quando o arquivo é uma fonte.

    `allow_alpha_layer` aceita também ProRes 4444 com alfa em `.mov` (MEDIA-02); quem pede é o plano, que
    restringe a fonte à camada de vídeo.
    """

    format_data = payload.get("format")
    streams = payload.get("streams")
    if not isinstance(format_data, dict) or not isinstance(streams, list):
        raise _error("MEDIA_UNSUPPORTED", "A fonte não possui metadados de mídia suportados.")

    extension = path.suffix.lower()
    format_names = {
        item.strip().lower()
        for item in str(format_data.get("format_name", "")).split(",")
        if item.strip()
    }
    expected_format = extension.removeprefix(".")
    if extension not in SUPPORTED_SOURCE_EXTENSIONS or expected_format not in format_names:
        raise _error("MEDIA_UNSUPPORTED", "O formato da fonte não é aceito.")

    typed_streams = [stream for stream in streams if isinstance(stream, dict)]
    if len(typed_streams) != len(streams):
        raise _error("MEDIA_UNSUPPORTED", "A fonte contém streams inválidos.")
    unsupported_streams = {
        str(stream.get("codec_type", "")).lower()
        for stream in typed_streams
        if stream.get("codec_type") not in {"audio", "video", *IGNORED_STREAM_CODEC_TYPES}
    }
    if unsupported_streams:
        raise _error("MEDIA_UNSUPPORTED", "A fonte contém streams não suportados.")

    audio_streams = [stream for stream in typed_streams if stream.get("codec_type") == "audio"]
    video_typed_streams = [stream for stream in typed_streams if stream.get("codec_type") == "video"]
    # Invariante de seleção de streams (T8 da phase 5): todo consumidor (`analysis/audio.py`,
    # `analysis/frames.py`, `render/ffmpeg_graph.py`, `render/proxy.py`, `process.stream_pcm`) escolhe
    # o vídeo por `v:0` e o áudio por `a:0`, a posição entre streams do MESMO tipo. Isso só é correto
    # porque (1) trilhas de dados não contam como vídeo nem como áudio, (2) há no máximo um stream de
    # áudio e um de vídeo real e (3) a miniatura anexada, que o FFmpeg conta como vídeo, nunca é o
    # primeiro stream de vídeo. A regra 3 é a recusa abaixo: sem ela `v:0` mapearia a miniatura.
    if video_typed_streams and _is_attached_picture(video_typed_streams[0]):
        raise _error(
            "MEDIA_UNSUPPORTED",
            "O primeiro stream de vídeo da fonte é uma miniatura anexada.",
        )
    video_streams = [stream for stream in video_typed_streams if not _is_attached_picture(stream)]
    if not audio_streams and not video_streams:
        raise _error("MEDIA_UNSUPPORTED", "A fonte não contém streams de mídia suportados.")
    if require_audio and len(audio_streams) != 1:
        raise _error("MEDIA_UNSUPPORTED", "A fonte deve conter exatamente um stream de áudio.")
    if len(audio_streams) > 1:
        raise _error("MEDIA_UNSUPPORTED", "A fonte deve conter no máximo um stream de áudio.")
    if require_video and len(video_streams) != 1:
        raise _error("MEDIA_UNSUPPORTED", "A fonte deve conter exatamente um stream de vídeo.")

    audio_codec: str | None = None
    if audio_streams:
        audio_codec = str(audio_streams[0].get("codec_name", "")).lower()
        if audio_codec not in SOURCE_AUDIO_CODECS[extension]:
            raise _error("MEDIA_UNSUPPORTED", "O codec de áudio da fonte não é aceito.")

    video_codec: str | None = None
    video_alpha = False
    if video_streams:
        if extension not in VIDEO_SOURCE_EXTENSIONS or len(video_streams) != 1:
            raise _error("MEDIA_UNSUPPORTED", "A fonte contém vídeo incompatível com o contrato.")
        video_codec = str(video_streams[0].get("codec_name", "")).lower()
        if (
            allow_alpha_layer
            and video_codec in ALPHA_LAYER_VIDEO_CODECS
            and extension in ALPHA_LAYER_EXTENSIONS
        ):
            if not _alpha_prores_is_supported(video_streams[0]):
                raise _error(
                    "MEDIA_UNSUPPORTED",
                    "O vídeo ProRes precisa ser 4444 com canal alfa.",
                )
            video_alpha = True
        elif video_codec not in SOURCE_VIDEO_CODECS:
            raise _error("MEDIA_UNSUPPORTED", "O codec de vídeo da fonte não é aceito.")
        if video_codec == "hevc" and not _hevc_is_supported(video_streams[0]):
            raise _error(
                "MEDIA_UNSUPPORTED",
                "O perfil ou o formato de pixel do vídeo HEVC não é aceito.",
            )

    duration = _parse_duration(format_data.get("duration"))
    if duration is None:
        for stream in (*audio_streams, *video_streams):
            duration = _stream_duration(stream)
            if duration is not None:
                break
    if duration is None:
        raise _error("MEDIA_UNSUPPORTED", "A duração da fonte não pôde ser determinada.")
    if enforce_source_limits and (
        size_bytes > MAX_SOURCE_SIZE_BYTES or duration > MAX_SOURCE_DURATION_SECONDS
    ):
        raise _error(
            "MEDIA_LIMIT_EXCEEDED",
            "A fonte excede o limite de tamanho ou duração permitido.",
        )

    sample_rate = None
    channels = None
    if audio_streams:
        try:
            sample_rate = int(audio_streams[0].get("sample_rate"))
        except (TypeError, ValueError):
            sample_rate = None
        try:
            channels = int(audio_streams[0].get("channels"))
        except (TypeError, ValueError):
            channels = None
    video_width = None
    video_height = None
    video_frame_rate = None
    video_frame_rate_ratio = None
    video_frame_rate_invalid = False
    color: dict[str, Any] = {}
    rotation = 0
    variable_frame_rate = False
    if video_streams:
        color = _video_color(video_streams[0])
        rotation = _video_rotation(video_streams[0])
        variable_frame_rate = _is_variable_frame_rate(video_streams[0])
        video_width = _parse_positive_int(video_streams[0].get("width"))
        video_height = _parse_positive_int(video_streams[0].get("height"))
        if rotation in QUARTER_TURN_ROTATIONS:
            # Dimensões exibidas: o FFmpeg gira o quadro no decode (o vídeo de celular em pé chega em pé ao grafo), e o
            # encaixe, o recorte, o `reframe`, o canvas da full e o proxy precisam da largura e da altura que chegam.
            video_width, video_height = video_height, video_width
        rate_value = video_streams[0].get("avg_frame_rate") or video_streams[0].get("r_frame_rate")
        video_frame_rate = _parse_frame_rate(rate_value)
        ratio_value = video_streams[0].get("r_frame_rate") if rate_value in (None, "", "0/0") else rate_value
        video_frame_rate_ratio = _parse_frame_rate_ratio(ratio_value)
        video_frame_rate_invalid = ratio_value not in (None, "", "0/0") and video_frame_rate_ratio is None
        # Teto de dimensão do vídeo da fonte: mesmo código e família dos tetos de tamanho e duração, com
        # mensagem fixa que não repete as dimensões recebidas.
        if enforce_source_limits and max(video_width or 0, video_height or 0) > MAX_VIDEO_DIMENSION:
            raise _error(
                "MEDIA_LIMIT_EXCEEDED",
                "O vídeo da fonte excede o limite de dimensão permitido.",
            )
    return MediaMetadata(
        path=path,
        container=expected_format,
        audio_codec=audio_codec,
        video_codec=video_codec,
        duration_seconds=duration,
        size_bytes=size_bytes,
        sample_rate=sample_rate,
        channels=channels,
        video_width=video_width,
        video_height=video_height,
        video_frame_rate=video_frame_rate,
        video_frame_rate_ratio=video_frame_rate_ratio,
        video_frame_rate_invalid=video_frame_rate_invalid,
        video_alpha=video_alpha,
        rotation=rotation,
        variable_frame_rate=variable_frame_rate,
        **color,
    )


def _with_frame_hdr(path: Path, metadata: MediaMetadata) -> MediaMetadata:
    """Soma o side data de HDR do primeiro quadro (mastering display, content light level) aos metadados do HEVC.

    O side data estático do HEVC só aparece nos quadros (`-show_frames`), não no stream; a leitura de um quadro só
    roda para HEVC que não marca transferência nem primárias, o único caso em que o arquivo pode ser HDR sem dizê-lo
    (HEVC marcado, como o das câmeras SDR, já tem a resposta no stream). Falha ou saída ilegível da sonda extra não
    recusa a fonte: o resultado é "sem side data" e a marcação do stream decide.
    """

    if (
        metadata.video_codec != "hevc"
        or metadata.hdr
        or metadata.color_transfer is not None
        or metadata.color_primaries is not None
    ):
        return metadata
    arguments = [
        "-v", "error", "-select_streams", "v:0", "-show_frames", "-read_intervals", "%+#1",
        "-print_format", "json", str(path),
    ]
    try:
        result = process.run_tool("ffprobe", arguments, timeout_seconds=15)
        frames = json.loads(result.stdout).get("frames") if result.returncode == 0 else None
    except (process.ProcessExecutionError, TypeError, ValueError, AttributeError):
        return metadata
    if not isinstance(frames, list) or not frames:
        return metadata
    if any(item in HDR_SIDE_DATA_TYPES for item in _side_data_types(frames[0])):
        return replace(metadata, hdr=True)
    return metadata


def _image_is_animated(path: Path) -> bool:
    """Detecta APNG e WebP animado sem depender de metadados temporais do FFprobe."""

    try:
        with path.open("rb") as source:
            if path.suffix.lower() == ".png":
                if source.read(8) != b"\x89PNG\r\n\x1a\n":
                    return True
                while True:
                    header = source.read(8)
                    if len(header) != 8:
                        return True
                    length = int.from_bytes(header[:4], "big")
                    chunk = header[4:]
                    if chunk == b"acTL":
                        return True
                    if chunk == b"IDAT":
                        return False
                    source.seek(length + 4, os.SEEK_CUR)
            if path.suffix.lower() == ".webp":
                header = source.read(21)
                return (
                    len(header) < 16
                    or header[:4] != b"RIFF"
                    or header[8:12] != b"WEBP"
                    or (header[12:16] == b"VP8X" and (len(header) < 21 or bool(header[20] & 2)))
                )
    except OSError as error:
        raise _error("SOURCE_INVALID", "Não foi possível ler a imagem.") from error
    return False


def _validate_image_probe_payload(
    path: Path, size_bytes: int, payload: dict[str, Any]
) -> MediaMetadata:
    """Aceita somente um stream raster estático cujo codec e formato correspondem à extensão."""

    expected_formats, expected_codec = IMAGE_FORMATS[path.suffix.lower()]
    format_data = payload.get("format")
    streams = payload.get("streams")
    if not isinstance(format_data, dict) or not isinstance(streams, list) or len(streams) != 1:
        raise _error("MEDIA_UNSUPPORTED", "A imagem não possui metadados compatíveis.")
    stream = streams[0]
    if (
        not isinstance(stream, dict)
        or format_data.get("format_name") not in expected_formats
        or stream.get("codec_type") != "video"
        or stream.get("codec_name") != expected_codec
        or _image_is_animated(path)
    ):
        raise _error("MEDIA_UNSUPPORTED", "O formato da imagem não é aceito.")
    width = _parse_positive_int(stream.get("width"))
    height = _parse_positive_int(stream.get("height"))
    if width is None or height is None:
        raise _error("MEDIA_UNSUPPORTED", "As dimensões da imagem são inválidas.")
    if size_bytes > MAX_IMAGE_SIZE_BYTES or max(width, height) > MAX_IMAGE_DIMENSION:
        raise _error("MEDIA_LIMIT_EXCEEDED", "A imagem excede os limites permitidos.")
    return MediaMetadata(
        path=path, container=path.suffix.lower().removeprefix("."),
        audio_codec=None, video_codec=expected_codec, duration_seconds=None,
        size_bytes=size_bytes, sample_rate=None, channels=None,
        video_width=width, video_height=height,
    )


def _inspect_media_file(
    input_path: str | Path,
    *,
    require_audio: bool,
    require_video: bool,
    allow_image: bool,
    enforce_source_limits: bool,
    allow_alpha_layer: bool = False,
) -> MediaMetadata:
    """Sonda um arquivo regular e aplica a política indicada sem duplicar o parser FFprobe."""

    path = resolve_source_path(input_path)
    is_image = allow_image and path.suffix.lower() in IMAGE_FORMATS
    if path.suffix.lower() not in SUPPORTED_SOURCE_EXTENSIONS and not is_image:
        raise _error("MEDIA_UNSUPPORTED", "A extensão da fonte não é aceita.")
    try:
        size_bytes = path.stat().st_size
    except OSError as error:
        raise _error("SOURCE_INVALID", "Não foi possível ler o tamanho da fonte.") from error
    if enforce_source_limits and size_bytes > (
        MAX_IMAGE_SIZE_BYTES if is_image else MAX_SOURCE_SIZE_BYTES
    ):
        raise _error("MEDIA_LIMIT_EXCEEDED", "A fonte excede o limite de tamanho permitido.")

    arguments = [
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        result = process.run_tool("ffprobe", arguments, timeout_seconds=15)
    except process.ProcessExecutionError as error:
        raise _map_process_error(error) from error
    if result.returncode != 0:
        raise _error("MEDIA_PROBE_FAILED", "Não foi possível inspecionar a fonte de mídia.")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, json.JSONDecodeError) as error:
        raise _error("MEDIA_PROBE_FAILED", "Os metadados da fonte são inválidos.") from error
    if not isinstance(payload, dict):
        raise _error("MEDIA_PROBE_FAILED", "Os metadados da fonte são inválidos.")
    if is_image:
        return _validate_image_probe_payload(path, size_bytes, payload)
    return _with_frame_hdr(path, _validate_probe_payload(
        path,
        size_bytes,
        payload,
        require_audio=require_audio,
        require_video=require_video,
        enforce_source_limits=enforce_source_limits,
        allow_alpha_layer=allow_alpha_layer,
    ))


def inspect_source(
    input_path: str | Path,
    *,
    require_audio: bool = True,
    require_video: bool = False,
    allow_image: bool = False,
    allow_alpha_layer: bool = False,
) -> MediaMetadata:
    """Inspeciona uma fonte local e mantém os limites de ingestão antes do processamento.

    `allow_alpha_layer` (MEDIA-02) é só do plano: análise, frames e transcrição continuam recusando ProRes.
    """

    return _inspect_media_file(
        input_path,
        require_audio=require_audio,
        require_video=require_video,
        allow_image=allow_image,
        enforce_source_limits=True,
        allow_alpha_layer=allow_alpha_layer,
    )


def inspect_rendered_artifact(
    input_path: str | Path,
    *,
    require_audio: bool,
) -> MediaMetadata:
    """Valida um MP4 renderizado sem aplicar os limites arbitrários das fontes de entrada."""

    return _inspect_media_file(
        input_path,
        require_audio=require_audio,
        require_video=True,
        allow_image=False,
        enforce_source_limits=False,
    )


def sha256_file(path: Path) -> str:
    """Calcula o hash da fonte em blocos para registrar a origem analisada."""

    try:
        return _sha256_file(path)
    except OSError as error:
        raise _error("SOURCE_INVALID", "Não foi possível ler a fonte de mídia.") from error
