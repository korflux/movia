"""Filtro FFmpeg livre do plano (PLAN-03): classificação dos filtros e validação pura da cadeia, sem I/O.

Responsabilidade: decidir se o texto de um campo `filter` do plano (`segments[].video.filter`, `segments[].audio.filter`,
`profile.filter`, `audio_processing.filter`) pode entrar no grafo único de `render/ffmpeg_graph.py`. A regra é fechada
por padrão: só passa o filtro que está na lista revisada da versão pinada do FFmpeg (`FFMPEG_CLASSIFIED_VERSION`) e é de
uma entrada e uma saída do mesmo tipo. Um FFmpeg mais novo com um filtro fora da lista recusa esse filtro até ele ser
classificado aqui; `tests/test_plan_filters.py` compara a lista com `ffmpeg -filters` e falha quando falta classificar.

O que fica de fora, e por quê:
- `IO_FILTERS`: leem ou gravam arquivo, recebem comando de fora ou carregam modelo (legendas ASS, LUT por arquivo,
  `sendcmd`, `zmq`, vidstab). Um `plan.json` recebido de outra pessoa os usaria para ler arquivos da máquina.
- `TIMING_FILTERS`: mudam o número de quadros, o relógio ou a duração (velocidade, repetição, desentrelaçamento que
  dobra a taxa, `zoompan`). A timeline, as camadas, as legendas e a revisão contam com a duração do plano.
- `HARDWARE_FILTERS`: exigem um dispositivo de hardware no grafo, que o grafo único não abre.
- Opção de arquivo dos filtros aceitos (`FILE_OPTIONS`, e qualquer chave com "file"): recusada; nesses filtros também o
  argumento posicional, porque a ordem posicional chega à opção de arquivo (o primeiro posicional do `drawtext` é
  `fontfile`).
Esses efeitos continuam possíveis por um derivado do agente (skill, seção "Fora do contrato").

A cadeia é linear: sem `[`, `]` e `;`, então ela não cria entradas, rótulos nem ramos e não alcança o resto do grafo;
filtros separados por vírgula. Aspas simples e barra invertida seguem a sintaxe do FFmpeg e são respeitadas na
separação. O grafo fecha a cadeia com as invariantes do ramo (canvas, SAR, formato de pixel, taxa de amostragem).
"""

from __future__ import annotations

import re

FILTER_MAX_CHARS = 4_096
FILTER_KINDS = ("video", "audio")
FILTER_FORBIDDEN_CHARACTERS = frozenset("[];")
FILTER_NAME_PATTERN = re.compile(r"[a-z0-9_]+(?:@[A-Za-z0-9_]+)?")
OPTION_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FILE_KEY_MARKER = "file"
FFMPEG_CLASSIFIED_VERSION = "9.0.1"

# Filtros de vídeo e de áudio aceitos: os de uma entrada e uma saída da 9.0.1, menos os bloqueados abaixo.
VIDEO_FILTERS = frozenset({
    "addroi", "alphaextract", "amplify", "atadenoise", "avgblur", "backgroundkey", "bbox", "bilateral",
    "bitplanenoise", "blackdetect", "blackframe", "blockdetect", "blurdetect", "boxblur", "cas", "ccrepack",
    "chromahold", "chromakey", "chromanr", "chromashift", "ciescope", "codecview", "colorbalance",
    "colorchannelmixer", "colorcontrast", "colorcorrect", "colordetect", "colorhold", "colorize", "colorkey",
    "colorlevels", "colormatrix", "colorspace", "colortemperature", "convolution", "copy", "crop", "cropdetect",
    "curves", "datascope", "dblur", "dctdnoiz", "deband", "deblock", "dedot", "deflate", "deflicker", "delogo",
    "deshake", "despill", "dilation", "drawbox", "drawgraph", "drawgrid", "drawtext", "drawvg", "edgedetect",
    "elbg", "entropy", "epx", "eq", "erosion", "exposure", "fade", "fftdnoiz", "fftfilt", "fieldorder",
    "fillborders", "floodfill", "format", "freezedetect", "fspp", "gblur", "geq", "gradfun", "grayworld",
    "greyedge", "hflip", "histeq", "histogram", "hqdn3d", "hqx", "hsvhold", "hsvkey", "hue", "huesaturation",
    "idet", "il", "inflate", "kerndeint", "kirsch", "lagfun", "latency", "lenscorrection", "limiter", "lumakey",
    "lut", "lutrgb", "lutyuv", "maskfun", "mcdeint", "median", "mestimate", "metadata", "monochrome", "negate",
    "nlmeans", "noformat", "noise", "normalize", "null", "oscilloscope", "owdenoise", "pad", "perms",
    "perspective", "phase", "photosensitivity", "pixdesctest", "pixelize", "pixscope", "pp7",
    "premultiply_dynamic", "prewitt", "pseudocolor", "qp", "readeia608", "readvitc", "removegrain", "rgbashift",
    "roberts", "rotate", "sab", "scale", "scdet", "scharr", "scroll", "selectivecolor", "setdar", "setfield",
    "setparams", "setrange", "setsar", "shear", "showinfo", "showpalette", "shufflepixels", "shuffleplanes",
    "sidedata", "signalstats", "siti", "smartblur", "sobel", "spp", "stereo3d", "super2xsai", "swaprect", "swapuv",
    "tblend", "thistogram", "tiltandshift", "tlut2", "tmedian", "tmidequalizer", "tmix", "tonemap", "transpose",
    "unsharp", "uspp", "v360", "vaguedenoiser", "vectorscope", "vflip", "vfrdet", "vibrance", "vignette",
    "vmafmotion", "waveform", "xbr", "yaepblur", "zscale",
})
AUDIO_FILTERS = frozenset({
    "acompressor", "acontrast", "acopy", "acrusher", "adeclick", "adeclip", "adecorrelate", "adelay", "adenorm",
    "aderivative", "adrc", "adynamicequalizer", "adynamicsmooth", "aecho", "aemphasis", "aeval", "aexciter",
    "afade", "afftdn", "afftfilt", "aformat", "afreqshift", "afwtdn", "agate", "aintegral", "alatency", "alimiter",
    "allpass", "ametadata", "anlmdn", "anull", "aperms", "aphaser", "aphaseshift", "apsyclip", "apulsator",
    "aresample", "asetnsamples", "ashowinfo", "asidedata", "asoftclip", "aspectralstats", "astats", "asubboost",
    "asubcut", "asupercut", "asuperpass", "asuperstop", "atilt", "bandpass", "bandreject", "bass", "biquad",
    "channelmap", "chorus", "compand", "compensationdelay", "crossfeed", "crystalizer", "dcshift", "deesser",
    "dialoguenhance", "drmeter", "dynaudnorm", "earwax", "equalizer", "extrastereo", "firequalizer", "flanger",
    "haas", "hdcd", "highpass", "highshelf", "loudnorm", "lowpass", "lowshelf", "mcompand", "pan", "replaygain",
    "silencedetect", "speechnorm", "stereotools", "stereowiden", "superequalizer", "surround", "tiltshelf",
    "treble", "tremolo", "vibrato", "virtualbass", "volume", "volumedetect",
})
# Leem ou gravam arquivo, recebem comando de fora ou carregam modelo ou biblioteca. A última linha vem do `ffmpeg-full` do
# Homebrew (macOS, 9.1), que traz filtros ausentes no build do Windows: `frei0r` carrega um plugin nativo pelo nome,
# `ocr` lê dados do Tesseract (`datapath`), `qrencode` lê `textfile` e `whisper` carrega modelo e grava `destination`.
IO_FILTERS = frozenset({
    "arnndn", "asendcmd", "ass", "azmq", "cover_rect", "fieldhint", "find_rect", "fsync", "lut1d", "lut3d",
    "removelogo", "sendcmd", "subtitles", "vidstabdetect", "vidstabtransform", "zmq",
    "frei0r", "ocr", "qrencode", "whisper",
})
# Mudam o número de quadros, o relógio ou a duração.
TIMING_FILTERS = frozenset({
    "abench", "acue", "aloop", "apad", "arealtime", "areverse", "asetpts", "asetrate", "asettb", "atempo", "atrim",
    "bench", "bwdif", "cue", "dejudder", "detelecine", "doubleweave", "estdif", "field", "fps", "framerate",
    "framestep", "graphmonitor", "interlace", "loop", "minterpolate", "mpdecimate", "nnedi", "palettegen",
    "pullup", "random", "realtime", "repeatfields", "reverse", "rubberband", "separatefields", "setpts", "settb",
    "shuffleframes", "silenceremove", "telecine", "thumbnail", "tile", "tinterlace", "tpad", "trim", "untile",
    "w3fdif", "weave", "yadif", "zoompan",
})
# Exigem dispositivo de hardware no grafo.
HARDWARE_FILTERS = frozenset({
    "bilateral_cuda", "bwdif_cuda", "chromakey_cuda", "colorspace_cuda", "deinterlace_d3d12", "deinterlace_qsv",
    "deinterlace_vaapi", "denoise_vaapi", "drawbox_vaapi", "frc_amf", "hwdownload", "hwmap", "hwupload",
    "hwupload_cuda", "mestimate_d3d12", "pad_cuda", "pad_vaapi", "procamp_vaapi", "scale_cuda", "scale_d3d11",
    "scale_d3d12", "scale_qsv", "scale_vaapi", "sharpness_vaapi", "sr_amf", "thumbnail_cuda", "tonemap_vaapi",
    "transpose_cuda", "transpose_vaapi", "vpp_amf", "vpp_qsv", "yadif_cuda",
    # `ffmpeg-full` do Homebrew (macOS, 9.1): Vulkan (MoltenVK), VideoToolbox e Core Image, todos na GPU.
    "avgblur_vulkan", "blackdetect_vulkan", "bwdif_vulkan", "chromaber_vulkan", "coreimage", "flip_vulkan",
    "fruc_vulkan", "gblur_vulkan", "hflip_vulkan", "interlace_vulkan", "nlmeans_vulkan", "scale_vt", "scale_vulkan",
    "scdet_vulkan", "transpose_vt", "transpose_vulkan", "vflip_vulkan", "yadif_videotoolbox",
})
# Opções de arquivo dos filtros aceitos (lidas de `ffmpeg -h filter=<nome>` na 9.0.1). Nesses filtros a opção é
# recusada pelo nome e o argumento posicional também.
FILE_OPTIONS = {
    "curves": frozenset({"psfile", "plot"}),
    "deshake": frozenset({"filename"}),
    "drawtext": frozenset({"fontfile", "textfile"}),
    "drawvg": frozenset({"file"}),
    "metadata": frozenset({"file"}),
    "ametadata": frozenset({"file"}),
    "selectivecolor": frozenset({"psfile"}),
    "firequalizer": frozenset({"dumpfile"}),
    "loudnorm": frozenset({"stats_file"}),
    "vmafmotion": frozenset({"stats_file"}),
}
ALLOWED_FILTERS = {"video": VIDEO_FILTERS, "audio": AUDIO_FILTERS}
BLOCKED_FILTERS = IO_FILTERS | TIMING_FILTERS | HARDWARE_FILTERS


class FilterError(ValueError):
    """Motivo público e estável da recusa de uma cadeia; repete no máximo o nome do filtro ou da opção recusada."""


def _split_unquoted(text: str, separator: str) -> list[str]:
    """Separa `text` em `separator` fora de aspas simples e de escape por barra invertida (sintaxe do FFmpeg)."""

    parts: list[str] = []
    current: list[str] = []
    quoted = False
    escaped = False
    for character in text:
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            current.append(character)
            escaped = True
        elif character == "'":
            current.append(character)
            quoted = not quoted
        elif character == separator and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(character)
    if quoted or escaped:
        raise FilterError("A cadeia de filtros tem aspas ou escape sem fechamento.")
    parts.append("".join(current))
    return parts


def filter_names(chain: str) -> list[str]:
    """Nomes dos filtros de uma cadeia já validada, na ordem (sem o sufixo `@instância`)."""

    return [item.strip().split("=", 1)[0].split("@", 1)[0] for item in _split_unquoted(chain, ",")]


def validate_filter_chain(value: object, kind: str) -> str:
    """Devolve a cadeia aceita (sem espaços nas pontas) ou lança `FilterError` com o motivo.

    `kind` é `video` ou `audio` e escolhe a lista de filtros aceitos.
    """

    if kind not in FILTER_KINDS:
        raise ValueError(kind)
    if not isinstance(value, str):
        raise FilterError("O filtro deve ser um texto.")
    chain = value.strip()
    if not chain or len(chain) > FILTER_MAX_CHARS:
        raise FilterError(f"O filtro deve ter de 1 a {FILTER_MAX_CHARS} caracteres.")
    if any(ord(character) < 32 or ord(character) == 127 for character in chain):
        raise FilterError("O filtro não pode ter caracteres de controle nem quebra de linha.")
    if FILTER_FORBIDDEN_CHARACTERS & set(chain):
        raise FilterError("O filtro é uma cadeia linear: '[', ']' e ';' não são aceitos.")
    for item in _split_unquoted(chain, ","):
        name_part, _, arguments = item.strip().partition("=")
        if not FILTER_NAME_PATTERN.fullmatch(name_part):
            raise FilterError("Cada filtro da cadeia deve começar por um nome válido.")
        name = name_part.split("@", 1)[0]
        if name in IO_FILTERS:
            raise FilterError(f"O filtro {name} lê ou grava arquivos e não é aceito no plano; use um derivado.")
        if name in TIMING_FILTERS:
            raise FilterError(
                f"O filtro {name} muda o tempo ou o número de quadros e não é aceito no plano; use um derivado."
            )
        if name in HARDWARE_FILTERS:
            raise FilterError(f"O filtro {name} exige hardware dedicado e não é aceito no plano.")
        if name not in ALLOWED_FILTERS[kind]:
            label = "vídeo" if kind == "video" else "áudio"
            raise FilterError(f"O filtro {name} não é um filtro de {label} aceito.")
        if not arguments:
            continue
        file_options = FILE_OPTIONS.get(name, frozenset())
        for token in _split_unquoted(arguments, ":"):
            key, separator, _ = token.partition("=")
            named = bool(separator) and OPTION_KEY_PATTERN.fullmatch(key.strip()) is not None
            if not named:
                if file_options:
                    raise FilterError(f"O filtro {name} só aceita opções nomeadas (chave=valor) no plano.")
                continue
            key = key.strip().lower()
            if FILE_KEY_MARKER in key or key in file_options:
                raise FilterError(f"A opção {key} do filtro {name} aponta para arquivo e não é aceita no plano.")
    return chain
