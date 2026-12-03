"""Validação estrita do plano v2 e cálculo da timeline resultante."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable
from typing import Any, NamedTuple

try:
    import winreg
except ImportError:  # pragma: no cover - somente hosts sem a API do Windows
    winreg = None

from .. import media
from ..analysis.speech import read_speech
from ..contracts import CliError, EXIT_CODES, reject_duplicate_json_keys
from ..dependencies import is_regular_path, is_windows, resolve_executable
from ..workdir import (
    ResolvedPlan,
    as_resolved_plan,
    is_source_id,
    list_plan_names,
    resolve_plan,
    resolve_source_path,
)
from .canonical import canonical_json, canonical_sha256
from .filters import FilterError, validate_filter_chain
from .lut import CubeError, validate_cube_file
from .schema import (
    HDR_TONEMAP_DEFAULT,
    ASPECT_RATIOS,
    BOX_FIELDS,
    BOX_MODES,
    DEFAULT_BOX_MODE,
    BOX_OPACITY_MAX,
    BOX_OPACITY_MIN,
    BOX_PADDING_MAX,
    BOX_PADDING_MIN,
    DEFAULT_BOX_COLOR,
    DEFAULT_BOX_OPACITY,
    DEFAULT_BOX_PADDING_PX,
    CAPTIONS_FIELDS,
    CAPTION_ITEM_FIELDS,
    CAPTION_STYLE_FIELDS,
    MIN_CAPTION_ITEMS,
    MAX_CAPTION_ITEMS,
    MAX_CAPTION_TEXT_CHARS,
    MAX_CAPTION_DURATION_SECONDS,
    MIN_CAPTION_OCCURRENCE_SECONDS,
    CAPTION_OVERLAP_TOLERANCE_SECONDS,
    DEFAULT_CAPTION_ALIGN,
    DEFAULT_CAPTION_BOXES,
    AUDIO_FIELDS,
    AUDIO_MODES,
    AUDIO_PROCESSING_FIELDS,
    DUCKING_DEFAULTS,
    DUCKING_FIELDS,
    DUCKING_RANGES,
    AUDIO_TRACK_FIELDS,
    AUDIO_TRACK_GAIN_MAX_DB,
    AUDIO_TRACK_GAIN_MIN_DB,
    AUDIO_TRACK_ROLES,
    GAIN_POINT_FIELDS,
    MAX_AUDIO_TRACK_GAIN_POINTS,
    MAX_AUDIO_TRACKS,
    CUBE_EXTENSION,
    CUT_FIELDS,
    CUT_TYPES,
    DEFAULT_MAX_FULL_WIDTH,
    DEFAULT_OUTLINE_COLOR,
    DEFAULT_REFRAME_INTERPOLATION,
    DEFAULT_REFRAME_ZOOM,
    DEFAULT_SHADOW_COLOR,
    DEFAULT_SHADOW_OPACITY,
    FIT_MODES,
    GRAIN_MAX,
    GRAIN_MIN,
    IMAGE_LAYER_FIELDS,
    KEYFRAME_FIELDS,
    LANDSCAPE_ASPECT_RATIO,
    LAYER_FIT_MODES,
    LAYER_TYPES,
    LETTERBOX_ASPECT_RATIO,
    LETTERBOX_BAND_FRACTION,
    LIMITER_FIELDS,
    LOOK_DEFAULTS,
    LOOK_FIELDS,
    LOOK_RANGES,
    MAX_CUT_DURATION_SECONDS,
    MAX_FULL_WIDTH_STEP,
    MAX_MAX_FULL_WIDTH,
    MAX_REFRAME_KEYFRAMES,
    MIN_MAX_FULL_WIDTH,
    MOTION_FIELDS,
    MOTION_STATE_FIELDS,
    MOTION_ZOOM_MAX,
    MOTION_ZOOM_MIN,
    OUTLINE_FIELDS,
    OUTLINE_REQUIRED_FIELDS,
    OUTLINE_WIDTH_MAX,
    OUTLINE_WIDTH_MIN,
    PLAN_SCHEMA_VERSION,
    PROFILE_FIELDS,
    REFRAME_FIELDS,
    REFRAME_INTERPOLATIONS,
    REFRAME_ZOOM_MAX,
    REFRAME_ZOOM_MIN,
    ROOT_FIELDS,
    SEGMENT_FIELDS,
    SHADOW_BLUR_MAX,
    SHADOW_BLUR_MIN,
    SHADOW_FIELDS,
    SHADOW_OFFSET_MAX,
    SHADOW_OFFSET_MIN,
    SHADOW_OPACITY_MAX,
    SHADOW_OPACITY_MIN,
    SHADOW_REQUIRED_FIELDS,
    SOURCE_FIELDS,
    SOURCE_KINDS,
    TEXT_ALIGNS,
    TEXT_LAYER_FIELDS,
    TRACK_FIELDS,
    VIDEO_LAYER_FIELDS,
    VIDEO_FIELDS,
    VIGNETTE_MAX,
    VIGNETTE_MIN,
    aspect_ratio_value,
    canvas_dimensions,
    letterbox_visible_box,
    plan_error,
    reject_unknown_fields,
    require_array,
    require_object,
)


MAX_PLAN_BYTES = 2 * 1024 * 1024
MAX_SEGMENTS = 1_000
MAX_LAYERS = 1_000
MAX_TIMELINE_DURATION_SECONDS = float(media.MAX_SOURCE_DURATION_SECONDS)
ASPECT_TOLERANCE = 1e-6
HEX_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
DEFAULT_AUDIO_PROCESSING = {
    "normalize_loudness": False,
    "target_lufs": -16.0,
    "limiter": {"enabled": False, "ceiling_dbfs": -1.0},
    "ducking": False,
}
FONT_FILE_EXTENSIONS = frozenset({".otc", ".otf", ".ttc", ".ttf"})
WINDOWS_FONT_REGISTRY_PATH = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
FONTCONFIG_TIMEOUT_SECONDS = 5


def _finite_number(value: Any, location: str) -> float:
    """Lê apenas números JSON finitos para impedir NaN e infinito na timeline."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise plan_error(f"O campo {location} deve ser um número finito.")
    try:
        parsed = float(value)
    except (OverflowError, ValueError) as error:
        raise plan_error(f"O campo {location} deve ser um número finito.") from error
    if not math.isfinite(parsed):
        raise plan_error(f"O campo {location} deve ser um número finito.")
    return parsed


def _positive_integer(value: Any, location: str, maximum: int) -> int:
    """Valida inteiros positivos usados em tamanho de fonte e estilo de lettering."""

    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= maximum:
        raise plan_error(f"O campo {location} deve ser um inteiro positivo válido.")
    return value


def _reject_nul(value: str, location: str) -> None:
    """Rejeita NUL em texto que será incorporado a argumentos de subprocessos."""

    if "\x00" in value:
        raise plan_error(f"O campo {location} contém caractere inválido.")


def _normalized_font_name(value: str) -> str:
    """Normaliza o nome humano da fonte para comparar registro, fontconfig e plano."""

    without_type = re.sub(r"\s*\([^)]*\)$", "", value)
    return " ".join(without_type.split()).casefold()


def _trusted_windows_font_directories() -> tuple[Path, ...]:
    """Lista diretórios de fontes do sistema e do usuário sem aceitar raízes arbitrárias."""

    candidates = (
        (
            os.environ.get("LOCALAPPDATA"),
            ("Microsoft", "Windows", "Fonts"),
        ),
        (
            os.environ.get("WINDIR") or os.environ.get("SystemRoot"),
            ("Fonts",),
        ),
    )
    directories: list[Path] = []
    for raw_root, suffix in candidates:
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        directory = Path(raw_root, *suffix)
        if is_regular_path(directory, directory=True) and directory not in directories:
            directories.append(directory)
    return tuple(directories)


def _path_is_within(candidate: Path, directory: Path) -> bool:
    """Confirma contenção lexical antes da validação física, sem seguir links no cálculo."""

    try:
        Path(os.path.abspath(os.fspath(candidate))).relative_to(
            Path(os.path.abspath(os.fspath(directory)))
        )
    except ValueError:
        return False
    return True


def _validated_font_file(
    candidate: Path,
    *,
    trusted_directories: tuple[Path, ...] = (),
) -> Path | None:
    """Aceita somente fonte regular, suportada e sem reparse point no caminho físico."""

    if candidate.suffix.casefold() not in FONT_FILE_EXTENSIONS:
        return None
    if trusted_directories and not any(
        _path_is_within(candidate, directory) for directory in trusted_directories
    ):
        return None
    try:
        return resolve_source_path(candidate)
    except (CliError, OSError, ValueError):
        return None


def _resolve_windows_font_file(name: str) -> Path | None:
    """Resolve o nome nas colmeias do Windows e materializa somente o arquivo registrado."""

    if winreg is None:
        return None
    trusted_directories = _trusted_windows_font_directories()
    if not trusted_directories:
        return None
    wanted = _normalized_font_name(name)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, WINDOWS_FONT_REGISTRY_PATH) as key:
                value_count = winreg.QueryInfoKey(key)[1]
                for index in range(value_count):
                    registered, raw_path, _ = winreg.EnumValue(key, index)
                    if not isinstance(registered, str) or _normalized_font_name(registered) != wanted:
                        continue
                    if not isinstance(raw_path, str) or not raw_path.strip() or len(raw_path) > 4_096:
                        continue
                    registry_path = Path(raw_path)
                    candidates = (
                        (registry_path,)
                        if registry_path.is_absolute()
                        else tuple(directory / registry_path for directory in trusted_directories)
                    )
                    for candidate in candidates:
                        resolved = _validated_font_file(
                            candidate,
                            trusted_directories=trusted_directories,
                        )
                        if resolved is not None:
                            return resolved
        except OSError:
            continue
    return None


def _fontconfig_name_matches(name: str, family: str, style: str) -> bool:
    """Evita aceitar o fallback silencioso do fontconfig para uma família inexistente."""

    wanted = _normalized_font_name(name)
    families = [_normalized_font_name(item) for item in family.split(",") if item.strip()]
    styles = [_normalized_font_name(item) for item in style.split(",") if item.strip()]
    return any(
        wanted == family_name
        or any(wanted == f"{family_name} {style_name}" for style_name in styles)
        for family_name in families
    )


def _escape_fontconfig_value(value: str) -> str:
    """Escapa os separadores de padrão do fontconfig (`-`, `:`, `,`); a barra invertida já é recusada no plano."""

    return re.sub(r"([-:,])", r"\\\1", value)


def _fontconfig_patterns(name: str) -> list[str]:
    """Padrões consultados, do mais literal ao particionado em família e estilo.

    O registro do Windows indexa "Arial Bold" como nome; o fontconfig só conhece a família "Arial" com o estilo
    "Bold" e, para o nome inteiro, devolve a fonte de fallback. Por isso, depois do nome literal, tenta cada corte
    "família:style=estilo" das palavras finais. A conferência de `_fontconfig_name_matches` continua valendo para
    todos, então um estilo inexistente ainda é recusado em vez de cair no Regular.
    """

    words = name.split()
    patterns = [name]
    for cut in range(len(words) - 1, 0, -1):
        family = _escape_fontconfig_value(" ".join(words[:cut]))
        style = _escape_fontconfig_value(" ".join(words[cut:]))
        patterns.append(f"{family}:style={style}")
    return patterns


def _resolve_fontconfig_font_file(name: str) -> Path | None:
    """Consulta o fontconfig por arquivo concreto, sem criar configuração lateral no trabalho."""

    executable = resolve_executable("fc-match")
    if executable is None:
        return None
    for pattern in _fontconfig_patterns(name):
        resolved = _query_fontconfig_font_file(executable, name, pattern)
        if resolved is not None:
            return resolved
    return None


def _query_fontconfig_font_file(executable: Path, name: str, pattern: str) -> Path | None:
    """Uma consulta ao `fc-match`; só devolve o arquivo se a família e o estilo achados correspondem a `name`."""

    try:
        result = subprocess.run(
            [
                str(executable),
                "-f",
                "%{family}\t%{style}\t%{file}\n",
                pattern,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=FONTCONFIG_TIMEOUT_SECONDS,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    stdout = result.stdout if isinstance(result.stdout, str) else ""
    if result.returncode != 0 or len(stdout) > 8_192:
        return None
    line = next((item for item in stdout.splitlines() if item.strip()), "")
    fields = line.split("\t", 2)
    if len(fields) != 3 or not _fontconfig_name_matches(name, fields[0], fields[1]):
        return None
    candidate = Path(fields[2].strip())
    if not candidate.is_absolute():
        return None
    return _validated_font_file(candidate)


def _resolve_font_file(name: str) -> Path | None:
    """Escolhe a descoberta nativa do host e devolve o arquivo seguro para o renderer."""

    # Windows mantém HKCU e HKLM; demais usam fc-match com rejeição de fallback silencioso.
    # Checa o helper central e o sys local para preservar os mocks vigentes de plataforma.
    if is_windows() or sys.platform == "win32":
        return _resolve_windows_font_file(name)
    return _resolve_fontconfig_font_file(name)


def _resolve_layer_fonts(layers: list[dict[str, Any]]) -> dict[str, str]:
    """Resolve uma vez cada fonte textual e mantém seus caminhos fora do contrato público."""

    resolved: dict[str, str] = {}
    for layer in layers:
        if layer["type"] != "text":
            continue
        name = str(layer["font"])
        if name in resolved:
            continue
        font_file = _resolve_font_file(name)
        if font_file is None:
            raise plan_error("A fonte da camada não possui um arquivo local utilizável.")
        resolved[name] = str(font_file)
    return resolved


def _rounded(value: float) -> float:
    """Arredonda tempos derivados para evitar ruído binário no resultado público."""

    return round(value, 6)


def _reject_non_finite_constant(value: str) -> None:
    """Impede que NaN ou infinito escapem do parser e contaminem o hash canônico."""

    raise ValueError(value)


def _resolve_plan_source(root: Path, raw_path: Any) -> Path:
    """Resolve fontes locais relativas ao trabalho sem aceitar URLs ou entradas vazias."""

    if not isinstance(raw_path, str) or not raw_path.strip() or len(raw_path) > 4_096:
        raise plan_error("Toda fonte do plano deve apontar para um arquivo local válido.")
    if "\x00" in raw_path or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw_path):
        raise plan_error("Toda fonte do plano deve apontar para um arquivo local válido.")
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
        absolute_candidate = Path(os.path.abspath(os.fspath(candidate)))
        try:
            absolute_candidate.relative_to(root)
        except ValueError as error:
            raise plan_error("Uma fonte relativa não pode sair do diretório de trabalho.") from error
        candidate = absolute_candidate
    try:
        return resolve_source_path(Path(os.path.abspath(os.fspath(candidate))))
    except (CliError, OSError, ValueError) as error:
        raise plan_error("Uma fonte do plano não é um arquivo local regular válido.") from error


def _is_local_path_text(raw_path: Any) -> bool:
    """Forma do texto de um caminho do plano (fonte, `.cube`): texto não vazio, até 4.096 caracteres, sem NUL nem URL."""

    return (
        isinstance(raw_path, str)
        and bool(raw_path.strip())
        and len(raw_path) <= 4_096
        and "\x00" not in raw_path
        and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw_path)
    )


def _validate_cube_path_text(raw_path: Any, location: str) -> None:
    """Forma do caminho de um `.cube` (`input_lut`, `look.path`): caminho local válido com extensão `.cube`.

    Só texto, sem tocar o disco; a resolução e o conteúdo são de `_resolve_luts`. A mensagem nomeia o campo e não
    repete o valor recebido.
    """

    if not _is_local_path_text(raw_path) or Path(raw_path).suffix.lower() != CUBE_EXTENSION:
        raise plan_error(f"O campo {location} deve ser o caminho local de um arquivo .cube.")


def _validate_look(value: Any, location: str) -> dict[str, Any]:
    """Valida `segments[].video.look` e devolve `{path, intensity}` com o padrão de `intensity` aplicado.

    `intensity` é número finito de `LOOK_RANGES` (booleano e texto são recusados); `path` é o texto de um `.cube`. Campo
    desconhecido é recusado. O arquivo em si é resolvido e lido por `_resolve_luts`.
    """

    look = require_object(value, location)
    reject_unknown_fields(look, LOOK_FIELDS, location)
    _validate_cube_path_text(look.get("path"), f"{location}.path")
    intensity = LOOK_DEFAULTS["intensity"]
    if "intensity" in look:
        intensity = _finite_number(look["intensity"], f"{location}.intensity")
        minimum, maximum = LOOK_RANGES["intensity"]
        if not minimum <= intensity <= maximum:
            raise plan_error(f"O campo {location}.intensity deve estar entre {minimum:g} e {maximum:g}.")
    return {"path": look["path"], "intensity": intensity}


def _resolve_luts(root: Path, document: dict[str, Any]) -> dict[str, str]:
    """Resolve e valida cada `.cube` do plano (`input_lut` das fontes e `look.path` dos segmentos), uma vez por caminho.

    O caminho segue a regra das fontes (`_resolve_plan_source`: relativo confinado ao trabalho, absoluto só arquivo
    regular, sem link nem reparse point) e o conteúdo a de `plan/lut.py`. Devolve `{caminho declarado: caminho
    resolvido}`, privado como `_resolved_font_files`: o grafo lê o arquivo dali e o plano mantém o texto declarado. A
    falha é `PLAN_INVALID` sem o caminho e sem o conteúdo do arquivo; nada é gravado.
    """

    declared = [source["input_lut"] for source in document["sources"] if "input_lut" in source]
    declared += [segment["video"]["look"]["path"] for segment in document["segments"] if "look" in segment["video"]]
    resolved: dict[str, str] = {}
    for raw_path in declared:
        if raw_path in resolved:
            continue
        try:
            path = _resolve_plan_source(root, raw_path)
        except CliError as error:
            raise plan_error("Um arquivo .cube do plano não é um arquivo local regular válido.") from error
        try:
            validate_cube_file(path)
        except CubeError as error:
            raise plan_error(str(error)) from error
        resolved[raw_path] = str(path)
    return resolved


def _color_is_active(document: dict[str, Any], source_records: list[dict[str, Any]]) -> bool:
    """Regra única de cor ativa (phase 21): o plano tem `look`, ou usa fonte com `input_lut`, ou usa fonte em faixa cheia.

    "Usa" é aparecer em um segmento ou em camada `type: "video"`; fonte declarada e não usada não ativa cor. Imagem e
    áudio nunca ativam (a imagem JPEG é `yuvj420p`, mas fica no caminho da 2.13.0). Plano sem cor ativa mantém o grafo, o
    comando e o `plan_sha256` da 2.13.0 byte a byte; a decisão de marcar a saída como BT.709/tv também sai daqui.
    """

    if any("look" in segment["video"] for segment in document["segments"]):
        return True
    used = {str(segment["video"]["source_id"]) for segment in document["segments"]}
    used |= {str(layer["source_id"]) for layer in document["layers"] if layer.get("type") == "video"}
    with_lut = {str(source["id"]) for source in document["sources"] if "input_lut" in source}
    full_range = {str(record["id"]) for record in source_records if record.get("color_range") == "pc"}
    # Fonte HDR com tone mapping (2.17.0) também ativa cor: a saída precisa da marca BT.709/tv.
    tonemapped = {str(record["id"]) for record in source_records if record.get("tonemap")}
    return bool(used & (with_lut | full_range | tonemapped))


def _mark_tonemapped_sources(document: dict[str, Any], source_records: list[dict[str, Any]]) -> None:
    """Põe `tonemap` no registro de cada fonte HDR de vídeo: verdadeiro com `profile.hdr_tonemap` ligado e sem `input_lut`.

    Fonte com `input_lut` não recebe tone mapping porque a LUT de conversão do fabricante já leva o sinal ao espaço de
    saída. O campo só existe nas fontes HDR, então o registro das demais é o de antes; ele alimenta `_color_is_active`,
    `hdr_warnings` e o grafo (`render/ffmpeg_graph._color_sources`).
    """

    enabled = bool(document["profile"].get("hdr_tonemap", HDR_TONEMAP_DEFAULT))
    with_lut = {str(source["id"]) for source in document["sources"] if "input_lut" in source}
    for record in source_records:
        if record.get("kind") == "video" and record.get("hdr"):
            record["tonemap"] = enabled and str(record["id"]) not in with_lut


def color_active(validation: dict[str, Any]) -> bool:
    """Lê a regra única de cor ativa do resultado de `load_validated_plan`; ausente (resultado antigo) é sem cor."""

    return bool(validation.get("_color_active", False))


def read_plan_bytes(target: Path | ResolvedPlan) -> tuple[Path, bytes, dict[str, Any]]:
    """Lê exclusivamente o `plan.json` do plano e devolve o caminho, os bytes lidos e o documento.

    Rejeita arquivo ausente, linkado ou excessivo, texto que não é UTF-8, JSON inválido, chave repetida e constante não
    finita. `target` é o plano resolvido (raiz ou `plans/<nome>/`) ou, por compatibilidade com a interface de revisão, a
    raiz já validada do trabalho. Os bytes servem a quem precisa conferir que o arquivo não mudou (a edição da legenda na
    revisão, P7); o documento vem desses mesmos bytes.
    """

    plan_path = target.plan if isinstance(target, ResolvedPlan) else target / "plan.json"
    if not is_regular_path(plan_path):
        raise plan_error("O trabalho deve conter um plan.json regular.")
    try:
        if plan_path.stat().st_size > MAX_PLAN_BYTES:
            raise plan_error("O plan.json excede o limite de tamanho permitido.")
        content = plan_path.read_bytes()
        if len(content) > MAX_PLAN_BYTES:
            raise plan_error("O plan.json excede o limite de tamanho permitido.")
        raw = content.decode("utf-8")
    except CliError:
        raise
    except (OSError, UnicodeError) as error:
        raise plan_error("Não foi possível ler o plan.json.") from error
    try:
        document = json.loads(
            raw,
            object_pairs_hook=reject_duplicate_json_keys,
            parse_constant=_reject_non_finite_constant,
        )
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise plan_error("O plan.json não contém JSON válido.") from error
    if not isinstance(document, dict):
        raise plan_error("O plan.json deve conter um objeto JSON na raiz.")
    return plan_path, content, document


def _read_plan(target: Path | ResolvedPlan) -> tuple[Path, dict[str, Any]]:
    """Lê exclusivamente o `plan.json` do plano (ver `read_plan_bytes`) e devolve o caminho e o documento."""

    plan_path, _, document = read_plan_bytes(target)
    return plan_path, document


def validate_document(plan: ResolvedPlan, document: dict[str, Any]) -> dict[str, Any]:
    """Valida um documento de plano em memória como se fosse o `plan.json` de `plan`, com o mesmo resultado da leitura.

    Fonte única da regra para quem monta um documento antes de publicá-lo (a edição da legenda na revisão, P7): a mesma
    validação de `load_validated_plan`, inclusive das fontes, sem ler o arquivo.
    """

    return _validate_loaded_plan(plan.root, plan.plan, document, plan.relative_plan_path)


def _validate_filter(container: dict[str, Any], kind: str, location: str) -> None:
    """Confere o filtro FFmpeg livre (`filter`) de um objeto do plano, quando declarado (PLAN-03, `plan/filters.py`).

    A recusa vira `PLAN_INVALID` com o caminho do campo e o motivo de `FilterError`, que nunca repete o texto recebido
    além do nome do filtro ou da opção. O grafo lê o texto do próprio documento; aqui só se decide se ele pode entrar.
    """

    if "filter" not in container:
        return
    try:
        validate_filter_chain(container["filter"], kind)
    except FilterError as error:
        raise plan_error(f"{location}.filter: {error}") from error


def _validate_profile(value: Any) -> tuple[str, int | None, bool]:
    """Valida o perfil e devolve proporção, teto final (explícito ou padrão, só no 16:9) e se há letterbox.

    Roda antes de qualquer inspeção de mídia. Nas proporções não 16:9 o tamanho da full é fixo
    (`schema.FIXED_CANVAS_DIMENSIONS`), então `max_full_width` seria um segundo teto com outro
    significado e é recusado em vez de ignorado; `letterbox` (2.39:1 dentro de um quadro 16:9) é
    recusado pelo mesmo motivo. `grain` e `vignette` valem em qualquer proporção, dentro das faixas
    de `schema.py`; o grafo os lê do próprio documento.
    """

    profile = require_object(value, "profile")
    reject_unknown_fields(profile, PROFILE_FIELDS, "profile")
    aspect_ratio = profile.get("aspect_ratio")
    if not isinstance(aspect_ratio, str) or aspect_ratio not in ASPECT_RATIOS:
        raise plan_error("O perfil de saída deve usar aspect_ratio 16:9, 9:16, 1:1 ou 4:5.")
    _validate_grain_and_vignette(profile)
    _validate_filter(profile, "video", "profile")
    if "hdr_tonemap" in profile and not isinstance(profile["hdr_tonemap"], bool):
        raise plan_error("O campo profile.hdr_tonemap deve ser booleano.")
    if aspect_ratio != LANDSCAPE_ASPECT_RATIO:
        if "max_full_width" in profile:
            raise plan_error("O campo profile.max_full_width só é aceito com aspect_ratio 16:9.")
        if "letterbox" in profile:
            raise plan_error("O campo profile.letterbox só é aceito com aspect_ratio 16:9.")
        return aspect_ratio, None, False
    letterbox = False
    if "letterbox" in profile:
        if profile["letterbox"] != LETTERBOX_ASPECT_RATIO or not isinstance(profile["letterbox"], str):
            raise plan_error(f"O campo profile.letterbox só aceita o valor {LETTERBOX_ASPECT_RATIO}.")
        letterbox = True
    max_full_width = profile.get("max_full_width", DEFAULT_MAX_FULL_WIDTH)
    if (
        isinstance(max_full_width, bool)
        or not isinstance(max_full_width, int)
        or not MIN_MAX_FULL_WIDTH <= max_full_width <= MAX_MAX_FULL_WIDTH
        or max_full_width % MAX_FULL_WIDTH_STEP != 0
    ):
        raise plan_error(
            "O campo profile.max_full_width deve ser um inteiro múltiplo de 32 entre 32 e 3840."
        )
    return aspect_ratio, max_full_width, letterbox


def _validate_grain_and_vignette(profile: dict[str, Any]) -> None:
    """Confere as faixas de `profile.grain` (inteiro) e `profile.vignette` (número finito), quando declarados."""

    if "grain" in profile:
        grain = profile["grain"]
        if isinstance(grain, bool) or not isinstance(grain, int) or not GRAIN_MIN <= grain <= GRAIN_MAX:
            raise plan_error(f"O campo profile.grain deve ser um inteiro entre {GRAIN_MIN} e {GRAIN_MAX}.")
    if "vignette" in profile:
        vignette = profile["vignette"]
        if (
            isinstance(vignette, bool)
            or not isinstance(vignette, (int, float))
            or not math.isfinite(vignette)
            or not VIGNETTE_MIN <= vignette <= VIGNETTE_MAX
        ):
            raise plan_error(f"O campo profile.vignette deve ser um número entre {VIGNETTE_MIN:g} e {VIGNETTE_MAX:g}.")


def _letterbox_warnings(
    layers: list[dict[str, Any]], captions: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Lista as caixas (camadas e estilo das legendas) que cruzam a borda de uma faixa do letterbox.

    Só o que atravessa a borda é aviso: texto inteiro sobre a faixa é uso válido (a faixa fica por
    baixo das camadas) e a caixa toda na área visível não tem o que avisar. As caixas padrão das
    legendas já nascem dentro da área visível; só as explícitas chegam a cruzar. Camadas têm índice
    1-based (`layer`); `edges` diz qual borda é cruzada (`top`, `bottom`). Não bloqueia.
    """

    top, bottom = LETTERBOX_BAND_FRACTION, 1 - LETTERBOX_BAND_FRACTION

    def crossed(box: dict[str, Any]) -> list[str]:
        start, end = float(box["y"]), float(box["y"]) + float(box["height"])
        return [
            name
            for name, edge in (("top", top), ("bottom", bottom))
            if start < edge - ASPECT_TOLERANCE and end > edge + ASPECT_TOLERANCE
        ]

    warnings: list[dict[str, Any]] = []
    for index, layer in enumerate(layers, 1):
        if edges := crossed(layer):
            warnings.append({"kind": "layer", "layer": index, "edges": edges})
    if captions is not None and (edges := crossed(captions["style"])):
        warnings.append({"kind": "captions", "edges": edges})
    return warnings


def _upscale_factor(
    segment: dict[str, Any],
    source: dict[str, Any],
    canvas_width: int,
    canvas_height: int,
) -> float:
    """Fator linear com que a fonte original é ampliada no canvas da full (acima de 1.0 amplia).

    Parte do enquadramento atual. Com `crop`, o recorte usado é o maior da proporção do canvas que
    cabe na fonte dividido pelo maior `zoom` dos keyframes (1.0 sem `reframe`, o recorte central),
    e o fator é a largura do canvas sobre a largura desse recorte (decisão 9 da spec). Com
    `contain` e `preserve` a imagem inteira cabe no canvas e o fator é o encolhimento ou a
    ampliação dessa escala. Em seguida multiplica pelo maior `zoom` entre `motion.from` e
    `motion.to` (decisão 15, R1): o `motion` é aplicado depois do enquadramento em qualquer `fit`
    e nunca convive com `reframe`, então só um dos dois fatores sai de 1.0. Sem `motion` o fator
    não muda; um `motion` só com zoom abaixo de 1.0 reduz o fator. Usa as dimensões da fonte
    original, que é o que a full lê; a preview e o proxy só reduzem.
    """

    source_width = float(source["video_width"])
    source_height = float(source["video_height"])
    if segment["fit"] != "crop":
        factor = min(canvas_width / source_width, canvas_height / source_height)
    else:
        reframe = segment.get("reframe")
        zoom = (
            max(item["zoom"] for item in reframe["keyframes"]) if reframe else DEFAULT_REFRAME_ZOOM
        )
        base_width = min(source_width, source_height * canvas_width / canvas_height)
        factor = canvas_width * zoom / base_width
    motion = segment.get("motion")
    if motion:
        factor *= max(motion["from"]["zoom"], motion["to"]["zoom"])
    return factor


def _calculated_profile(
    aspect_ratio: str,
    max_full_width: int | None,
    source_records: list[dict[str, Any]],
    timeline_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Monta `data.profile`: proporção, canvas da full e lista de ampliações.

    No 16:9 informa também o teto e a largura efetiva, sem ampliar a primeira fonte visual da
    timeline. `full_width`/`full_height` vêm de `schema.canvas_dimensions`, a mesma função que a
    full lê ao renderizar, para o envelope e o arquivo nunca divergirem. `upscale` lista, com o
    índice 1-based da timeline (o `index` de `timeline.segments[]`) e o fator arredondado a 2
    casas, os segmentos ampliados acima de 1.0; ampliar não bloqueia, só avisa o agente.
    `letterbox_warnings` (caixas sobre a borda de uma faixa) é acrescentado por quem chama, só com
    letterbox e só havendo aviso (ver `_letterbox_warnings`).
    """

    sources_by_id = {record["id"]: record for record in source_records}
    first_source = sources_by_id[timeline_segments[0]["video_source_id"]]
    source_width = first_source.get("video_width")
    if isinstance(source_width, bool) or not isinstance(source_width, int) or source_width <= 0:
        raise plan_error("A largura da primeira fonte visual não pôde ser determinada.")
    full_width, full_height = canvas_dimensions(
        aspect_ratio, source_width, max_full_width, final=True
    )
    profile: dict[str, Any] = {"aspect_ratio": aspect_ratio}
    if aspect_ratio == LANDSCAPE_ASPECT_RATIO:
        profile["max_full_width"] = max_full_width
        profile["effective_full_width"] = min(source_width, max_full_width)
    profile["full_width"] = full_width
    profile["full_height"] = full_height
    upscale: list[dict[str, Any]] = []
    for segment in timeline_segments:
        factor = round(
            _upscale_factor(
                segment, sources_by_id[segment["video_source_id"]], full_width, full_height
            ),
            2,
        )
        if factor > 1.0:
            upscale.append({"segment": segment["index"], "factor": factor})
    profile["upscale"] = upscale
    return profile


def _validate_source_structure(value: Any) -> None:
    """Valida a forma das fontes antes de permitir qualquer inspeção de mídia."""

    sources = require_array(value, "sources")
    if not sources:
        raise plan_error("O plano deve declarar ao menos uma fonte.")
    for source_value in sources:
        source = require_object(source_value, "sources[]")
        reject_unknown_fields(source, SOURCE_FIELDS, "sources[]")
        source_id = source.get("id")
        kind = source.get("kind")
        raw_path = source.get("path")
        if not is_source_id(source_id):
            raise plan_error("Cada fonte deve ter um ID seguro e único.")
        if not isinstance(kind, str) or kind not in SOURCE_KINDS:
            raise plan_error("Cada fonte deve ter um ID único e um tipo suportado.")
        if not _is_local_path_text(raw_path):
            raise plan_error("Toda fonte do plano deve apontar para um arquivo local válido.")
        if "input_lut" in source:
            if kind != "video":
                raise plan_error("O campo sources[].input_lut só é aceito em fonte de vídeo.")
            _validate_cube_path_text(source["input_lut"], "sources[].input_lut")
    ids = [str(source["id"]) for source in sources]
    if len(ids) != len(set(ids)):
        raise plan_error("Cada fonte deve ter um ID único e um tipo suportado.")


def _validate_motion(value: Any, location: str) -> dict[str, dict[str, float]]:
    """Valida e normaliza os estados completos de movimento antes do uso no FFmpeg."""

    motion = require_object(value, location)
    reject_unknown_fields(motion, MOTION_FIELDS, location)
    normalized: dict[str, dict[str, float]] = {}
    for state_name in ("from", "to"):
        state_location = f"{location}.{state_name}"
        state = require_object(motion.get(state_name), state_location)
        reject_unknown_fields(state, MOTION_STATE_FIELDS, state_location)
        x = _finite_number(state.get("x"), f"{state_location}.x")
        y = _finite_number(state.get("y"), f"{state_location}.y")
        zoom = _finite_number(state.get("zoom"), f"{state_location}.zoom")
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            raise plan_error("Os pontos x e y do movimento devem estar entre 0 e 1.")
        if not MOTION_ZOOM_MIN <= zoom <= MOTION_ZOOM_MAX:
            raise plan_error("O zoom do movimento deve estar entre 0.5 e 4.0.")
        normalized[state_name] = {
            "x": _rounded(x),
            "y": _rounded(y),
            "zoom": _rounded(zoom),
        }
    return normalized


def _validate_reframe(video: dict[str, Any], location: str) -> dict[str, list[dict[str, Any]]]:
    """Valida e normaliza `segments[].video.reframe` (foco estático ou keyframes) sem tocar em mídia.

    Roda na fronteira estrutural, antes de qualquer FFprobe, e de novo em `_validate_video` para
    obter a forma normalizada (mesmo padrão do `motion`). Só usa campos do próprio segmento: o
    `fit`, a ausência de `motion` e a duração `out_s - in_s` contra a qual `t_s` é conferido.
    Normaliza `zoom` e `interpolation` para seus padrões e arredonda os números como o `motion`;
    a ordem estritamente crescente é checada sobre os `t_s` já arredondados, para dois instantes
    que só diferem além da 6ª casa não gerarem uma divisão por zero no grafo.
    """

    reframe = require_object(video["reframe"], f"{location}.reframe")
    reject_unknown_fields(reframe, REFRAME_FIELDS, f"{location}.reframe")
    keyframes = require_array(reframe.get("keyframes"), f"{location}.reframe.keyframes")
    if not 1 <= len(keyframes) <= MAX_REFRAME_KEYFRAMES:
        raise plan_error(
            f"O reenquadramento deve declarar de 1 a {MAX_REFRAME_KEYFRAMES} keyframes."
        )
    if video.get("fit") != "crop":
        raise plan_error("O reenquadramento exige fit crop.")
    if "motion" in video:
        raise plan_error("Um segmento não pode declarar motion e reframe ao mesmo tempo.")
    duration = _rounded(
        _finite_number(video.get("out_s"), f"{location}.out_s")
        - _finite_number(video.get("in_s"), f"{location}.in_s")
    )

    normalized: list[dict[str, Any]] = []
    for keyframe_value in keyframes:
        keyframe_location = f"{location}.reframe.keyframes[]"
        keyframe = require_object(keyframe_value, keyframe_location)
        reject_unknown_fields(keyframe, KEYFRAME_FIELDS, keyframe_location)
        t_s = _rounded(_finite_number(keyframe.get("t_s"), f"{keyframe_location}.t_s"))
        x = _finite_number(keyframe.get("x"), f"{keyframe_location}.x")
        y = _finite_number(keyframe.get("y"), f"{keyframe_location}.y")
        zoom = _finite_number(
            keyframe.get("zoom", DEFAULT_REFRAME_ZOOM), f"{keyframe_location}.zoom"
        )
        interpolation = keyframe.get("interpolation", DEFAULT_REFRAME_INTERPOLATION)
        if not isinstance(interpolation, str) or interpolation not in REFRAME_INTERPOLATIONS:
            raise plan_error("A interpolação do keyframe deve ser ease ou linear.")
        if not 0 <= x <= 1 or not 0 <= y <= 1:
            raise plan_error("Os pontos x e y do keyframe devem estar entre 0 e 1.")
        if not REFRAME_ZOOM_MIN <= zoom <= REFRAME_ZOOM_MAX:
            raise plan_error("O zoom do keyframe deve estar entre 1.0 e 4.0.")
        if (
            t_s < 0
            or t_s > duration + ASPECT_TOLERANCE
            or (normalized and t_s <= normalized[-1]["t_s"])
        ):
            raise plan_error("Os keyframes devem ter t_s crescente dentro da duração do segmento.")
        normalized.append(
            {
                "t_s": t_s,
                "x": _rounded(x),
                "y": _rounded(y),
                "zoom": _rounded(zoom),
                "interpolation": interpolation,
            }
        )
    return {"keyframes": normalized}


def _validate_segment_structure(value: Any) -> None:
    """Valida objetos e números dos segmentos antes de consultar suas fontes reais."""

    segments = require_array(value, "segments")
    if not segments:
        raise plan_error("O plano deve declarar ao menos um segmento.")
    if len(segments) > MAX_SEGMENTS:
        raise plan_error("O plano excede o limite de segmentos permitido.")
    for segment_value in segments:
        segment = require_object(segment_value, "segments[]")
        reject_unknown_fields(segment, SEGMENT_FIELDS, "segments[]")
        video = require_object(segment.get("video"), "segments[].video")
        reject_unknown_fields(video, VIDEO_FIELDS, "segments[].video")
        source_id = video.get("source_id")
        if not is_source_id(source_id):
            raise plan_error("Cada segmento deve referenciar uma fonte de vídeo válida.")
        fit = video.get("fit")
        if not isinstance(fit, str) or fit not in FIT_MODES:
            raise plan_error("Cada vídeo deve declarar fit preserve, contain ou crop.")
        _finite_number(video.get("in_s"), "segments[].video.in_s")
        _finite_number(video.get("out_s"), "segments[].video.out_s")
        if "motion" in video:
            _validate_motion(video["motion"], "segments[].video.motion")
        if "reframe" in video:
            _validate_reframe(video, "segments[].video")
        if "look" in video:
            _validate_look(video["look"], "segments[].video.look")
        _validate_filter(video, "video", "segments[].video")

        audio = require_object(segment.get("audio"), "segments[].audio")
        reject_unknown_fields(audio, AUDIO_FIELDS, "segments[].audio")
        mode = audio.get("mode")
        if not isinstance(mode, str) or mode not in AUDIO_MODES:
            raise plan_error("O modo de áudio do segmento não é suportado.")
        if mode == "mute" and "filter" in audio:
            raise plan_error("segments[].audio.filter: um segmento mute não tem áudio para filtrar.")
        _validate_filter(audio, "audio", "segments[].audio")
        tracks = require_array(audio.get("tracks"), "segments[].audio.tracks")
        for track_value in tracks:
            track = require_object(track_value, "segments[].audio.tracks[]")
            reject_unknown_fields(track, TRACK_FIELDS, "segments[].audio.tracks[]")
            track_source_id = track.get("source_id")
            if not is_source_id(track_source_id):
                raise plan_error("Cada faixa deve referenciar uma fonte com áudio compatível.")
            _finite_number(track.get("in_s"), "segments[].audio.tracks[].in_s")
            _finite_number(track.get("out_s"), "segments[].audio.tracks[].out_s")
            _finite_number(track.get("gain_db"), "segments[].audio.tracks[].gain_db")
            if "loop" in track and not isinstance(track["loop"], bool):
                raise plan_error("O campo loop da faixa deve ser booleano.")
def _validate_cuts_structure(value: Any) -> list[dict[str, Any]]:
    """Valida a forma explícita dos cortes sem ainda calcular sua sobreposição temporal."""

    cuts = require_array(value, "cuts")
    normalized: list[dict[str, Any]] = []
    for cut_value in cuts:
        cut = require_object(cut_value, "cuts[]")
        reject_unknown_fields(cut, CUT_FIELDS, "cuts[]")
        after_segment = cut.get("after_segment")
        if (
            isinstance(after_segment, bool)
            or not isinstance(after_segment, int)
            or after_segment < 1
        ):
            raise plan_error("O campo cuts[].after_segment deve ser um índice inteiro positivo.")
        cut_type = cut.get("type")
        if not isinstance(cut_type, str) or cut_type not in CUT_TYPES:
            raise plan_error("O tipo do corte deve ser j ou l.")
        duration = _finite_number(cut.get("duration_s"), "cuts[].duration_s")
        if not 0 < duration <= MAX_CUT_DURATION_SECONDS:
            raise plan_error("A duração do corte deve estar entre zero e trinta segundos.")
        normalized_cut = {
            "after_segment": after_segment,
            "type": cut_type,
            "duration_s": _rounded(duration),
        }
        if "crossfade" in cut:
            if not isinstance(cut["crossfade"], bool):
                raise plan_error("O campo cuts[].crossfade deve ser booleano.")
            if cut["crossfade"]:
                # Só o `true` segue adiante: `false` e ausente são o mesmo corte para o grafo e para a timeline.
                normalized_cut["crossfade"] = True
        normalized.append(normalized_cut)
    return normalized


def _validate_layer_geometry(layer: dict[str, Any], location: str) -> None:
    """Valida intervalo e caixa normalizada comuns a todas as camadas visuais."""

    start = _finite_number(layer.get("start_s"), f"{location}.start_s")
    end = _finite_number(layer.get("end_s"), f"{location}.end_s")
    if start < 0 or end <= start:
        raise plan_error("O intervalo da camada deve ser finito e crescente.")
    x = _finite_number(layer.get("x"), f"{location}.x")
    y = _finite_number(layer.get("y"), f"{location}.y")
    width = _finite_number(layer.get("width"), f"{location}.width")
    height = _finite_number(layer.get("height"), f"{location}.height")
    if (
        x < 0
        or y < 0
        or width <= 0
        or height <= 0
        or x > 1
        or y > 1
        or width > 1
        or height > 1
        or x + width > 1 + ASPECT_TOLERANCE
        or y + height > 1 + ASPECT_TOLERANCE
    ):
        raise plan_error("A caixa da camada deve permanecer dentro do canvas normalizado.")


def _validate_style_object(
    value: Any, location: str, allowed: frozenset[str], required: frozenset[str]
) -> dict[str, Any]:
    """Abre um objeto de estilo (`shadow`, `outline` ou `box`): tipo, allowlist e campos obrigatórios.

    `null` e qualquer valor fora de objeto são recusados (não existe "ausente" por `null`); a
    ausência do campo inteiro é tratada por quem chama. A ordem dos obrigatórios é alfabética para
    a mensagem ser determinística.
    """

    style = require_object(value, location)
    reject_unknown_fields(style, allowed, location)
    for name in sorted(required):
        if name not in style:
            raise plan_error(f"O campo {location}.{name} é obrigatório.")
    return style


def _style_integer(style: dict[str, Any], name: str, location: str, minimum: int, maximum: int) -> int:
    """Lê um inteiro de estilo em pixels; booleano, decimal e texto não valem como inteiro."""

    value = style[name]
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise plan_error(
            f"O campo {location}.{name} deve ser um inteiro entre {minimum} e {maximum}."
        )
    return value


def _style_color(style: dict[str, Any], location: str, default: str) -> str:
    """Lê a cor `#RRGGBB` de um estilo (ou o padrão); só cores que casam o padrão chegam ao grafo."""

    color = style.get("color", default)
    if not isinstance(color, str) or not HEX_COLOR_PATTERN.fullmatch(color):
        raise plan_error(f"O campo {location}.color deve estar no formato hexadecimal #RRGGBB.")
    return color


def _validate_text_style(layer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Valida e normaliza `shadow`, `outline` e `box` de uma camada de texto, sem tocar em mídia.

    Devolve só os estilos declarados, já com os padrões aplicados (`color` preto e `opacity` 0.5 na
    sombra, `color` preto no contorno, `color` preto, `opacity` 1 e `padding_px` 10 na caixa) e a
    opacidade arredondada como os demais números do plano. `box: {}` é válido (todos os campos têm padrão).
    Os valores em pixels são os da largura da full; o grafo os escala na preview. O plano canônico
    e o hash continuam sendo os do documento escrito pelo operador, como no `reframe`.
    """

    normalized: dict[str, dict[str, Any]] = {}
    if "shadow" in layer:
        location = "layers[].shadow"
        shadow = _validate_style_object(layer["shadow"], location, SHADOW_FIELDS, SHADOW_REQUIRED_FIELDS)
        offset_x = _style_integer(shadow, "offset_x_px", location, SHADOW_OFFSET_MIN, SHADOW_OFFSET_MAX)
        offset_y = _style_integer(shadow, "offset_y_px", location, SHADOW_OFFSET_MIN, SHADOW_OFFSET_MAX)
        blur = _style_integer(shadow, "blur_px", location, SHADOW_BLUR_MIN, SHADOW_BLUR_MAX)
        color = _style_color(shadow, location, DEFAULT_SHADOW_COLOR)
        opacity = _finite_number(shadow.get("opacity", DEFAULT_SHADOW_OPACITY), f"{location}.opacity")
        if not SHADOW_OPACITY_MIN <= opacity <= SHADOW_OPACITY_MAX:
            raise plan_error(
                f"O campo {location}.opacity deve estar entre "
                f"{SHADOW_OPACITY_MIN:g} e {SHADOW_OPACITY_MAX:g}."
            )
        normalized["shadow"] = {
            "offset_x_px": offset_x,
            "offset_y_px": offset_y,
            "blur_px": blur,
            "color": color,
            "opacity": _rounded(opacity),
        }
    if "outline" in layer:
        location = "layers[].outline"
        outline = _validate_style_object(layer["outline"], location, OUTLINE_FIELDS, OUTLINE_REQUIRED_FIELDS)
        normalized["outline"] = {
            "width_px": _style_integer(outline, "width_px", location, OUTLINE_WIDTH_MIN, OUTLINE_WIDTH_MAX),
            "color": _style_color(outline, location, DEFAULT_OUTLINE_COLOR),
        }
    if "box" in layer:
        location = "layers[].box"
        box = _validate_style_object(layer["box"], location, BOX_FIELDS, frozenset())
        opacity = _finite_number(box.get("opacity", DEFAULT_BOX_OPACITY), f"{location}.opacity")
        if not BOX_OPACITY_MIN <= opacity <= BOX_OPACITY_MAX:
            raise plan_error(
                f"O campo {location}.opacity deve estar entre {BOX_OPACITY_MIN:g} e {BOX_OPACITY_MAX:g}."
            )
        if "padding_px" in box:
            padding = _style_integer(box, "padding_px", location, BOX_PADDING_MIN, BOX_PADDING_MAX)
        else:
            padding = DEFAULT_BOX_PADDING_PX
        mode = box.get("mode", DEFAULT_BOX_MODE)
        if not isinstance(mode, str) or mode not in BOX_MODES:
            raise plan_error(f"O campo {location}.mode deve ser {' ou '.join(BOX_MODES)}.")
        normalized["box"] = {
            "color": _style_color(box, location, DEFAULT_BOX_COLOR),
            "opacity": _rounded(opacity),
            "padding_px": padding,
            # Só aparece quando declarado: a caixa de bloco (o padrão) fica com o estilo normalizado de antes.
            **({"mode": mode} if "mode" in box else {}),
        }
    return normalized


def _validate_layers_structure(value: Any) -> tuple[list[dict[str, Any]], dict[int, dict[str, dict[str, Any]]]]:
    """Valida camadas v2, inclusive texto em coordenadas livres, sem consultar mídia.

    Devolve as camadas como escritas e, por índice de `layers[]`, o estilo normalizado
    (`shadow`/`outline`/`box`) das camadas de texto que o declaram; o grafo lê esse mapa em vez de
    reaplicar os padrões.
    """

    layers = require_array(value, "layers")
    if len(layers) > MAX_LAYERS:
        raise plan_error("O plano excede o limite de camadas permitido.")
    fields_by_type = {
        "text": TEXT_LAYER_FIELDS,
        "image": IMAGE_LAYER_FIELDS,
        "video": VIDEO_LAYER_FIELDS,
    }
    text_styles: dict[int, dict[str, dict[str, Any]]] = {}
    for layer_index, layer_value in enumerate(layers):
        layer = require_object(layer_value, "layers[]")
        layer_type = layer.get("type")
        if not isinstance(layer_type, str) or layer_type not in LAYER_TYPES:
            raise plan_error("O tipo da camada deve ser text, image ou video.")
        location = "layers[]"
        reject_unknown_fields(layer, fields_by_type[layer_type], location)
        _validate_layer_geometry(layer, location)
        if layer_type == "text":
            text = layer.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 4_096:
                raise plan_error("O texto da camada deve ser uma string não vazia.")
            _reject_nul(text, "layers[].text")
            font = layer.get("font")
            if (
                not isinstance(font, str)
                or not font.strip()
                or len(font) > 128
                or "/" in font
                or "\\" in font
            ):
                raise plan_error("A fonte da camada deve ser um nome instalado válido.")
            _reject_nul(font, "layers[].font")
            _positive_integer(layer.get("size_px"), "layers[].size_px", 512)
            color = layer.get("color")
            if not isinstance(color, str) or not HEX_COLOR_PATTERN.fullmatch(color):
                raise plan_error("A cor da camada deve estar no formato hexadecimal #RRGGBB.")
            if (
                not isinstance(layer.get("align"), str)
                or layer.get("align") not in TEXT_ALIGNS
            ):
                raise plan_error("O alinhamento da camada de texto é inválido.")
            if not isinstance(layer.get("wrap"), bool):
                raise plan_error("A opção wrap da camada de texto deve ser booleana.")
            text_style = _validate_text_style(layer)
            if text_style:
                text_styles[layer_index] = text_style
        elif layer_type == "image":
            source_id = layer.get("source_id")
            if not is_source_id(source_id):
                raise plan_error("A camada de imagem deve referenciar uma fonte válida.")
            if layer.get("fit") not in LAYER_FIT_MODES:
                raise plan_error("A camada de imagem deve declarar fit contain ou crop.")
        else:
            source_id = layer.get("source_id")
            if not is_source_id(source_id):
                raise plan_error("A camada de vídeo deve referenciar uma fonte válida.")
            _finite_number(layer.get("in_s"), "layers[].in_s")
            _finite_number(layer.get("out_s"), "layers[].out_s")
            if layer.get("fit") not in LAYER_FIT_MODES:
                raise plan_error("A camada de vídeo deve declarar fit contain ou crop.")
    return layers, text_styles


def _validate_captions_structure(value: Any, aspect_ratio: str, letterbox: bool = False) -> dict[str, Any]:
    """Fecha a borda das legendas sem mídia e reutiliza o contrato textual das camadas.

    O portador temporário de camada só aplica geometria, fonte, tamanho, cor e efeitos já
    existentes. Não entra no documento canônico nem na timeline de camadas. A caixa pode
    declarar campos individuais, completados com o padrão da proporção; com `letterbox` o padrão
    do 16:9 é reescalado para a área visível (`schema.letterbox_visible_box`), então a legenda sem
    caixa explícita nunca cai sobre a faixa.
    """

    captions = require_object(value, "captions")
    reject_unknown_fields(captions, CAPTIONS_FIELDS, "captions")
    style = require_object(captions.get("style"), "captions.style")
    reject_unknown_fields(style, CAPTION_STYLE_FIELDS, "captions.style")
    default_box = DEFAULT_CAPTION_BOXES[aspect_ratio]
    normalized_style = {
        **(letterbox_visible_box(default_box) if letterbox else default_box), **style,
        "align": style.get("align", DEFAULT_CAPTION_ALIGN), "wrap": True,
    }
    carrier = {**normalized_style, "type": "text", "text": "caption", "start_s": 0, "end_s": 1}
    try:
        _, effects = _validate_layers_structure([carrier])
    except CliError as error:
        raise plan_error(error.message.replace("layers[]", "captions.style").replace("camada", "legenda")) from error
    normalized_style.update(effects.get(0, {}))
    items = require_array(captions.get("items"), "captions.items")
    if not MIN_CAPTION_ITEMS <= len(items) <= MAX_CAPTION_ITEMS:
        raise plan_error(f"O campo captions.items deve declarar de {MIN_CAPTION_ITEMS} a {MAX_CAPTION_ITEMS} itens.")
    for value in items:
        item = require_object(value, "captions.items[]")
        reject_unknown_fields(item, CAPTION_ITEM_FIELDS, "captions.items[]")
        source_id = item.get("source_id")
        if not is_source_id(source_id):
            raise plan_error("A legenda deve referenciar uma fonte válida.")
        start = _finite_number(item.get("in_s"), "captions.items[].in_s")
        end = _finite_number(item.get("out_s"), "captions.items[].out_s")
        if start < 0 or end <= start or end - start > MAX_CAPTION_DURATION_SECONDS:
            raise plan_error("O intervalo da legenda deve ser crescente e ter no máximo 30 segundos.")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_CAPTION_TEXT_CHARS:
            raise plan_error("O texto da legenda deve ser não vazio e ter até 200 caracteres.")
        _reject_nul(text, "captions.items[].text")
    return {"style": normalized_style, "items": items}


class _Placement(NamedTuple):
    """Onde uma faixa de áudio da fonte soa na timeline: janela `[timeline_start_s, timeline_end_s]` lendo a fonte de
    `in_s` a `out_s`; com `loop` o recorte `[in_s, out_s]` se repete até o fim da janela."""

    timeline_start_s: float
    timeline_end_s: float
    in_s: float
    out_s: float
    loop: bool


MAX_DUCKING_SPEECH_RUNS = 20_000
"""Teto de fragmentos de fala de uma fonte em tempo de timeline: uma fonte de 1 h tem no máximo cerca de 12.000 pausas de
0,3 s, então o teto só barra a expansão de um `loop` curto sobre uma timeline longa (memória e expressão do grafo)."""


def _segment_placements(
    segments: list[dict[str, Any]], timeline_segments: list[dict[str, Any]]
) -> dict[str, list[_Placement]]:
    """Faixas de áudio dos segmentos (`keep`, `replace` e `mix`) por fonte, com a janela de áudio de cada segmento.

    O render só ouve `audio_duration_s` do grupo (J e L já estão nas janelas validadas); segmento `mute` não tem faixas.
    """

    placements: dict[str, list[_Placement]] = {}
    for segment, timeline in zip(segments, timeline_segments, strict=True):
        start = float(timeline["audio_start_s"])
        end = start + float(timeline["audio_duration_s"])
        for track in segment["audio"]["tracks"]:
            placements.setdefault(track["source_id"], []).append(
                _Placement(start, end, float(track["in_s"]), float(track["out_s"]), bool(track.get("loop", False)))
            )
    return placements


def _source_to_timeline(
    placements: Iterable[_Placement], intervals: Iterable[tuple[float, float]], *, include_loops: bool
) -> list[tuple[float, float]]:
    """Mapa único de intervalos DA FONTE para a timeline, pelas faixas que a tocam (legendas e fala do ducking).

    Cada intervalo é cortado ao que a faixa lê (`in_s` até o que cabe na janela de áudio) e deslocado para a janela. Com
    `include_loops` a faixa em `loop` repete o recorte `[in_s, out_s]` até o fim da janela (período `out_s - in_s`), e cada
    repetição é mapeada como a faixa simples; sem ele a faixa em `loop` é ignorada (as legendas não a tratam como fala). A
    expansão que passa de `MAX_DUCKING_SPEECH_RUNS` fragmentos (por fonte, antes da união) é `PLAN_INVALID`.
    """

    fragments: list[tuple[float, float]] = []
    intervals = list(intervals)
    for placement in placements:
        if placement.loop and not include_loops:
            continue
        if placement.loop:
            # Só os intervalos dentro do recorte repetem; sem nenhum, um período minúsculo não vira laço inútil.
            relevant = [item for item in intervals if item[1] > placement.in_s and item[0] < placement.out_s]
            period = placement.out_s - placement.in_s
            window = placement.timeline_end_s - placement.timeline_start_s
            repetitions = max(1, math.ceil(window / period - 1e-9)) if relevant else 0
        else:
            relevant, period, repetitions = intervals, 0.0, 1
        for repetition in range(repetitions):
            base = placement.timeline_start_s + repetition * period
            for interval_start, interval_end in relevant:
                start = max(interval_start, placement.in_s)
                end = min(interval_end, placement.in_s + (placement.timeline_end_s - base))
                if placement.loop:
                    end = min(end, placement.out_s)
                if end > start:
                    offset = base - placement.in_s
                    fragments.append((start + offset, end + offset))
                    if len(fragments) > MAX_DUCKING_SPEECH_RUNS:
                        raise plan_error("A fala detectada excede o limite de trechos do ducking.")
    return fragments


def _union_intervals(fragments: Iterable[tuple[float, float]]) -> list[list[float]]:
    """Une fragmentos que se tocam ou se sobrepõem, em ordem. O epsilon só absorve arredondamento binário."""

    merged: list[list[float]] = []
    for start, end in sorted(fragments):
        if merged and start <= merged[-1][1] + 1e-12:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _map_captions(
    captions: dict[str, Any], source_map: dict[str, dict[str, Any]],
    segments: list[dict[str, Any]], timeline_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Intersecciona fala e áudio ouvido, une ocorrências do item e recusa falas concorrentes.

    J/L já estão nas janelas validadas. `out_s` da faixa pode cobrir mais que a janela:
    o render só ouve `audio_duration_s`; loops não representam fala. A união precede o
    mínimo legível, para fragmentos contíguos curtos formarem uma ocorrência válida.
    """

    by_source: dict[str, list[tuple[float, float, int]]] = {}
    items = captions["items"]
    for index, item in enumerate(items, 1):
        source = source_map.get(item["source_id"])
        if source is None or source["metadata"].audio_codec is None:
            raise plan_error("A legenda deve referenciar uma fonte com áudio compatível.")
        start, end = float(item["in_s"]), float(item["out_s"])
        duration = source["metadata"].duration_seconds
        if duration is None or end > duration:
            raise plan_error("O intervalo da legenda está fora da duração da fonte.")
        by_source.setdefault(item["source_id"], []).append((start, end, index))
    for intervals in by_source.values():
        intervals.sort()
        latest_end, latest_index = -1.0, 0
        for start, end, index in intervals:
            if latest_end - start > CAPTION_OVERLAP_TOLERANCE_SECONDS + 1e-12:
                raise plan_error(f"As legendas {latest_index} e {index} se sobrepõem na fonte.")
            if end > latest_end:
                latest_end, latest_index = end, index

    placements = _segment_placements(segments, timeline_segments)
    occurrences: list[dict[str, Any]] = []
    unplaced: list[int] = []
    for index, item in enumerate(items, 1):
        # Loops não representam fala (`include_loops=False`); a união precede o mínimo legível.
        merged = _union_intervals(
            _source_to_timeline(
                placements.get(item["source_id"], ()), [(float(item["in_s"]), float(item["out_s"]))], include_loops=False
            )
        )
        placed = [
            {"item": index, "start_s": _rounded(start), "end_s": _rounded(end)}
            for start, end in merged
            if end - start + 1e-12 >= MIN_CAPTION_OCCURRENCE_SECONDS
        ]
        occurrences.extend(placed)
        if not placed:
            unplaced.append(index)
    occurrences.sort(key=lambda occurrence: (occurrence["start_s"], occurrence["end_s"], occurrence["item"]))
    active: list[dict[str, Any]] = []
    for occurrence in occurrences:
        active = [other for other in active if other["end_s"] - occurrence["start_s"] > CAPTION_OVERLAP_TOLERANCE_SECONDS + 1e-12]
        for other in active:
            if other["item"] != occurrence["item"]:
                raise plan_error(f"As legendas {other['item']} e {occurrence['item']} se sobrepõem na timeline.")
        active.append(occurrence)
    return {"items": len(items), "occurrences": occurrences, "unplaced": unplaced}


def _validate_plan_structure(
    document: dict[str, Any],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[int, dict[str, dict[str, Any]]],
    dict[str, Any],
]:
    """Fecha a fronteira estrutural v2 antes de qualquer chamada ao FFprobe."""

    _validate_source_structure(document.get("sources"))
    _validate_segment_structure(document.get("segments"))
    cuts = _validate_cuts_structure(document.get("cuts"))
    layers, text_styles = _validate_layers_structure(document.get("layers"))
    audio_processing = _validate_audio_processing(document.get("audio_processing"))
    return cuts, layers, text_styles, audio_processing


def _inspect_sources(root: Path, value: Any) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Valida IDs, tipos, caminhos e metadados reais de todas as fontes declaradas."""

    sources = require_array(value, "sources")
    if not sources:
        raise plan_error("O plano deve declarar ao menos uma fonte.")
    by_id: dict[str, dict[str, Any]] = {}
    by_path: dict[Path, media.MediaMetadata] = {}
    output: list[dict[str, Any]] = []
    for item in sources:
        source = require_object(item, "sources[]")
        reject_unknown_fields(source, SOURCE_FIELDS, "sources[]")
        source_id = source.get("id")
        kind = source.get("kind")
        if not is_source_id(source_id):
            raise plan_error("Cada fonte deve ter um ID seguro e único.")
        if source_id in by_id or not isinstance(kind, str) or kind not in SOURCE_KINDS:
            raise plan_error("Cada fonte deve ter um ID único e um tipo suportado.")
        path = _resolve_plan_source(root, source.get("path"))
        if kind == "audio" and path.suffix.lower() not in media.PLAN_AUDIO_SOURCE_EXTENSIONS:
            raise plan_error("Uma fonte declarada como áudio deve usar MP3 ou WAV PCM S16LE.")
        metadata = by_path.get(path)
        if metadata is None:
            try:
                # Fonte de vídeo pode ser ProRes 4444 com alfa (MEDIA-02); o uso fica restrito à camada de
                # vídeo por `_validate_video`, que recusa a fonte com alfa como vídeo-base de segmento.
                metadata = media.inspect_source(
                    path, require_audio=False, require_video=False,
                    **({"allow_image": True} if kind == "image" else {}),
                    **({"allow_alpha_layer": True} if kind == "video" else {}),
                )
            except CliError as error:
                if error.code == "DEPENDENCY_MISSING":
                    raise
                # O `source_id` já passou por `is_source_id`, então pode ir na mensagem sem expor caminho nem metadado.
                raise plan_error(
                    f"A fonte {source_id} não possui formato ou metadados compatíveis; "
                    "converta-a com source normalize."
                ) from error
            by_path[path] = metadata
        if kind == "video" and (metadata.video_codec is None or metadata.duration_seconds is None):
            raise plan_error("Uma fonte declarada como vídeo precisa conter vídeo compatível.")
        if kind == "audio" and metadata.audio_codec is None:
            raise plan_error("Uma fonte declarada como áudio precisa conter áudio compatível.")
        if kind == "image" and metadata.duration_seconds is not None:
            raise plan_error("Uma fonte declarada como imagem precisa conter imagem estática compatível.")
        record = {
            "id": source_id,
            "kind": kind,
            "path": str(path),
            "container": metadata.container,
            "audio_codec": metadata.audio_codec,
            "video_codec": metadata.video_codec,
            "duration_seconds": (
                _rounded(metadata.duration_seconds)
                if metadata.duration_seconds is not None else None
            ),
            "size_bytes": metadata.size_bytes,
            "video_width": metadata.video_width,
            "video_height": metadata.video_height,
            "video_frame_rate": (
                _rounded(metadata.video_frame_rate)
                if metadata.video_frame_rate is not None
                else None
            ),
        }
        # Só aparece quando verdadeiro, para o registro das fontes sem alfa continuar o mesmo de antes.
        if metadata.video_alpha:
            record["video_alpha"] = True
        # Idem para a rotação de exibição, informativa: só aparece numa fonte girada, cujas dimensões já são as exibidas.
        if metadata.rotation:
            record["rotation"] = metadata.rotation
        # Idem para a taxa variável provável, que alimenta `vfr_warnings`.
        if metadata.variable_frame_rate:
            record["variable_frame_rate"] = True
        if kind == "video":
            # Cor marcada no arquivo (phase 21), só nas fontes de vídeo: imagem e áudio não ativam cor. `null` é "sem
            # marcação" (tratada como BT.709); `hdr` e `dolby_vision` alimentam `hdr_warnings`.
            record.update(
                color_space=metadata.color_space,
                color_transfer=metadata.color_transfer,
                color_primaries=metadata.color_primaries,
                color_range=metadata.color_range,
                hdr=metadata.hdr,
                dolby_vision=metadata.dolby_vision,
            )
        by_id[source_id] = {"definition": source, "metadata": metadata, "record": record}
        output.append(record)
    return by_id, output


def _validate_video(
    value: Any,
    source_map: dict[str, dict[str, Any]],
    location: str,
    aspect_ratio: str,
) -> tuple[dict[str, Any], media.MediaMetadata]:
    """Valida fonte visual, intervalo e ajuste de um segmento contra a proporção do perfil."""

    video = require_object(value, location)
    reject_unknown_fields(video, VIDEO_FIELDS, location)
    if "motion" in video:
        video = {**video, "motion": _validate_motion(video["motion"], f"{location}.motion")}
    if "reframe" in video:
        video = {**video, "reframe": _validate_reframe(video, location)}
    if "look" in video:
        video = {**video, "look": _validate_look(video["look"], f"{location}.look")}
    source_id = video.get("source_id")
    if (
        not isinstance(source_id, str)
        or source_id not in source_map
        or source_map[source_id]["definition"]["kind"] != "video"
        or source_map[source_id]["metadata"].video_codec is None
    ):
        raise plan_error("Cada segmento deve referenciar uma fonte de vídeo válida.")
    source = source_map[source_id]["metadata"]
    if source.video_alpha:
        raise plan_error("Vídeo com transparência só pode ser usado em camada de vídeo, não como vídeo do segmento.")
    start = _finite_number(video.get("in_s"), f"{location}.in_s")
    end = _finite_number(video.get("out_s"), f"{location}.out_s")
    fit = video.get("fit")
    if start < 0 or end <= start or end > source.duration_seconds + ASPECT_TOLERANCE:
        raise plan_error("O intervalo de vídeo está fora da duração da fonte.")
    if not isinstance(fit, str) or fit not in FIT_MODES:
        raise plan_error("Cada vídeo deve declarar fit preserve, contain ou crop.")
    if not source.video_width or not source.video_height:
        raise plan_error("A proporção da fonte de vídeo não pôde ser determinada.")
    source_ratio = source.video_width / source.video_height
    if fit == "preserve" and abs(source_ratio - aspect_ratio_value(aspect_ratio)) > ASPECT_TOLERANCE:
        raise plan_error(
            f"Uma fonte fora de {aspect_ratio} precisa declarar fit contain ou crop."
        )
    return video, source


def _validate_track(
    value: Any,
    source_map: dict[str, dict[str, Any]],
    required_duration: float,
    location: str,
) -> dict[str, Any]:
    """Valida intervalo, ganho e cobertura de uma faixa na janela global do grupo."""

    track = require_object(value, location)
    reject_unknown_fields(track, TRACK_FIELDS, location)
    source_id = track.get("source_id")
    if (
        not isinstance(source_id, str)
        or source_id not in source_map
        or source_map[source_id]["metadata"].audio_codec is None
    ):
        raise plan_error("Cada faixa deve referenciar uma fonte com áudio compatível.")
    source = source_map[source_id]["metadata"]
    start = _finite_number(track.get("in_s"), f"{location}.in_s")
    end = _finite_number(track.get("out_s"), f"{location}.out_s")
    gain = _finite_number(track.get("gain_db"), f"{location}.gain_db")
    loop = track.get("loop", False)
    if start < 0 or end <= start or end > source.duration_seconds + ASPECT_TOLERANCE:
        raise plan_error("O intervalo de áudio está fora da duração da fonte.")
    if not AUDIO_TRACK_GAIN_MIN_DB <= gain <= AUDIO_TRACK_GAIN_MAX_DB:
        raise plan_error("O ganho de cada faixa deve estar entre -60 e +12 dB.")
    if not isinstance(loop, bool):
        raise plan_error("O campo loop da faixa deve ser booleano.")
    if not loop and end - start + ASPECT_TOLERANCE < required_duration:
        raise plan_error("A faixa de áudio não cobre a duração necessária do grupo.")
    return track


def _validate_audio(
    value: Any,
    source_map: dict[str, dict[str, Any]],
    video_source_id: str,
    required_duration: float,
    location: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Valida o modo de áudio e a cobertura necessária da janela global do grupo."""

    audio = require_object(value, location)
    reject_unknown_fields(audio, AUDIO_FIELDS, location)
    mode = audio.get("mode")
    if not isinstance(mode, str) or mode not in AUDIO_MODES:
        raise plan_error("O modo de áudio do segmento não é suportado.")
    tracks = require_array(audio.get("tracks"), f"{location}.tracks")
    if mode == "mute" and tracks:
        raise plan_error("Um segmento mute não pode declarar faixas de áudio.")
    if mode == "keep" and len(tracks) != 1:
        raise plan_error("Um segmento keep deve declarar exatamente uma faixa.")
    if mode == "replace" and len(tracks) != 1:
        raise plan_error("Um segmento replace deve declarar exatamente uma faixa.")
    if mode == "mix" and len(tracks) < 2:
        raise plan_error("Um segmento mix deve declarar ao menos duas faixas.")
    validated_tracks = [
        _validate_track(track, source_map, required_duration, f"{location}.tracks[]")
        for track in tracks
    ]
    if mode == "keep" and validated_tracks[0].get("source_id") != video_source_id:
        raise plan_error("O modo keep deve usar o áudio da própria fonte visual.")
    return audio, validated_tracks


def _resolve_audio_windows(
    cuts: list[dict[str, Any]],
    visual_segments: list[dict[str, Any]],
) -> list[tuple[float, float]]:
    """Calcula janelas globais de áudio e rejeita cortes incompatíveis com os segmentos."""

    audio_starts = [float(item["start_s"]) for item in visual_segments]
    audio_ends = [float(item["end_s"]) for item in visual_segments]
    seen_boundaries: set[int] = set()

    for cut in cuts:
        boundary = int(cut["after_segment"])
        if boundary >= len(visual_segments):
            raise plan_error("O corte referencia uma fronteira inexistente entre segmentos.")
        if boundary in seen_boundaries:
            raise plan_error("Cada fronteira de segmentos pode declarar somente um corte.")
        seen_boundaries.add(boundary)

        duration = float(cut["duration_s"])
        previous_duration = float(visual_segments[boundary - 1]["duration_s"])
        next_duration = float(visual_segments[boundary]["duration_s"])
        if (
            duration + ASPECT_TOLERANCE >= previous_duration
            or duration + ASPECT_TOLERANCE >= next_duration
        ):
            raise plan_error(
                "A duração do corte deve ser menor que a duração dos dois segmentos adjacentes."
            )

        if cut["type"] == "j":
            target_index = boundary
            if visual_segments[target_index]["segment"]["audio"]["mode"] == "mute":
                raise plan_error("Um corte J não pode estender um segmento em mute.")
            audio_starts[target_index] = _rounded(
                float(visual_segments[target_index]["start_s"]) - duration
            )
        else:
            target_index = boundary - 1
            if visual_segments[target_index]["segment"]["audio"]["mode"] == "mute":
                raise plan_error("Um corte L não pode estender um segmento em mute.")
            audio_ends[target_index] = _rounded(
                float(visual_segments[target_index]["end_s"]) + duration
            )

    return [
        (_rounded(start), _rounded(end))
        for start, end in zip(audio_starts, audio_ends, strict=True)
    ]


def _validate_segments(
    value: Any,
    source_map: dict[str, dict[str, Any]],
    cuts: list[dict[str, Any]],
    aspect_ratio: str,
) -> tuple[list[dict[str, Any]], float]:
    """Valida a timeline visual e depois aplica as janelas globais de áudio dos cortes.

    `aspect_ratio` é a proporção do perfil, contra a qual `fit: "preserve"` compara cada fonte. Cada segmento ao lado de um
    corte com `crossfade` traz `crossfade_in_s` (o seguinte) ou `crossfade_out_s` (o anterior), com a duração do corte;
    sem crossfade as chaves não existem e a timeline é a da 2.9.0.
    """

    segments = require_array(value, "segments")
    if not segments:
        raise plan_error("O plano deve declarar ao menos um segmento.")
    if len(segments) > MAX_SEGMENTS:
        raise plan_error("O plano excede o limite de segmentos permitido.")
    visual_segments: list[dict[str, Any]] = []
    timeline_end = 0.0
    for index, item in enumerate(segments, start=1):
        segment = require_object(item, "segments[]")
        reject_unknown_fields(segment, SEGMENT_FIELDS, "segments[]")
        video, _ = _validate_video(
            segment.get("video"), source_map, "segments[].video", aspect_ratio
        )
        duration = float(video["out_s"]) - float(video["in_s"])
        if timeline_end + duration > MAX_TIMELINE_DURATION_SECONDS + ASPECT_TOLERANCE:
            raise plan_error("A timeline excede a duração máxima permitida.")
        visual_segments.append(
            {
                "segment": segment,
                "video": video,
                "index": index,
                "start_s": _rounded(timeline_end),
                "end_s": _rounded(timeline_end + duration),
                "duration_s": _rounded(duration),
            }
        )
        timeline_end += duration

    audio_windows = _resolve_audio_windows(cuts, visual_segments)
    # Crossfade (phase 18): a sobreposição de um corte J ou L tem exatamente `duration_s` (`_resolve_audio_windows`) e
    # termina no fim da janela de áudio do segmento anterior e começa no início da janela do seguinte, nos dois tipos
    # de corte. Por isso o fade-out cobre os últimos `d` do anterior e o fade-in os primeiros `d` do seguinte.
    crossfade_out = {int(cut["after_segment"]): float(cut["duration_s"]) for cut in cuts if cut.get("crossfade")}
    crossfade_in = {int(cut["after_segment"]) + 1: float(cut["duration_s"]) for cut in cuts if cut.get("crossfade")}
    timeline_segments: list[dict[str, Any]] = []
    for visual_segment, (audio_start, audio_end) in zip(
        visual_segments,
        audio_windows,
        strict=True,
    ):
        segment = visual_segment["segment"]
        video = visual_segment["video"]
        audio, tracks = _validate_audio(
            segment.get("audio"),
            source_map,
            str(video["source_id"]),
            audio_end - audio_start,
            "segments[].audio",
        )
        timeline_segment = {
            "index": visual_segment["index"],
            "start_s": visual_segment["start_s"],
            "end_s": visual_segment["end_s"],
            "duration_s": visual_segment["duration_s"],
            "audio_start_s": audio_start,
            "audio_end_s": audio_end,
            "audio_duration_s": _rounded(audio_end - audio_start),
            "video_source_id": video["source_id"],
            "fit": video["fit"],
            "audio_mode": audio["mode"],
            "audio_source_ids": [track["source_id"] for track in tracks],
        }
        if visual_segment["index"] in crossfade_in:
            timeline_segment["crossfade_in_s"] = crossfade_in[visual_segment["index"]]
        if visual_segment["index"] in crossfade_out:
            timeline_segment["crossfade_out_s"] = crossfade_out[visual_segment["index"]]
        if "motion" in video:
            timeline_segment["motion"] = video["motion"]
        if "reframe" in video:
            timeline_segment["reframe"] = video["reframe"]
        if "look" in video:
            timeline_segment["look"] = video["look"]
        timeline_segments.append(timeline_segment)
    return timeline_segments, _rounded(timeline_end)


def _validate_audio_tracks(
    value: Any,
    source_map: dict[str, dict[str, Any]],
    timeline_duration: float,
) -> list[dict[str, Any]]:
    """Valida `audio_tracks[]` (phase 17) e devolve cada trilha normalizada, com os padrões aplicados.

    Roda depois da timeline porque `end_s` é limitado pela duração dela. Cada trilha tem posição própria
    (`start_s` e `end_s` na timeline), independente dos segmentos; `in_s` é o início na fonte, e `fade_in_s`,
    `fade_out_s` e `gain_points[].t_s` contam do início da trilha. A fonte segue a regra das faixas de segmento
    (qualquer fonte declarada com áudio compatível). Sem `loop`, a fonte precisa cobrir `in_s + duração`; com `loop`
    ela é repetida a partir de `in_s`.

    O item normalizado traz todos os campos (padrões: `in_s` 0, `gain_db` 0, `loop` false, fades 0, `gain_points`
    vazia) e `out_s`, o fim da leitura da fonte, que o grafo usa como o `out_s` das faixas de segmento: `in_s + duração`
    sem `loop` e a duração da fonte com `loop`. Mensagens fixas, sem ecoar valor do plano.
    """

    items = require_array(value, "audio_tracks")
    if len(items) > MAX_AUDIO_TRACKS:
        raise plan_error("O plano excede o limite de trilhas de áudio permitido.")
    tracks: list[dict[str, Any]] = []
    for item in items:
        location = "audio_tracks[]"
        track = require_object(item, location)
        reject_unknown_fields(track, AUDIO_TRACK_FIELDS, location)
        role = track.get("role")
        if not isinstance(role, str) or role not in AUDIO_TRACK_ROLES:
            raise plan_error("Cada trilha de áudio deve declarar role voice, music ou effect.")
        source_id = track.get("source_id")
        if (
            not isinstance(source_id, str)
            or source_id not in source_map
            or source_map[source_id]["metadata"].audio_codec is None
        ):
            raise plan_error("Cada trilha de áudio deve referenciar uma fonte com áudio compatível.")
        source_duration = source_map[source_id]["metadata"].duration_seconds
        start = _finite_number(track.get("start_s"), f"{location}.start_s")
        end = _finite_number(track.get("end_s"), f"{location}.end_s")
        in_s = _finite_number(track.get("in_s", 0), f"{location}.in_s")
        gain = _finite_number(track.get("gain_db", 0), f"{location}.gain_db")
        fade_in = _finite_number(track.get("fade_in_s", 0), f"{location}.fade_in_s")
        fade_out = _finite_number(track.get("fade_out_s", 0), f"{location}.fade_out_s")
        loop = track.get("loop", False)
        if not isinstance(loop, bool):
            raise plan_error("O campo loop da trilha de áudio deve ser booleano.")
        if start < 0 or end <= start or end > timeline_duration + ASPECT_TOLERANCE:
            raise plan_error("O intervalo da trilha de áudio está fora da timeline.")
        duration = end - start
        if in_s < 0 or source_duration is None or in_s >= source_duration:
            raise plan_error("O início da trilha de áudio está fora da duração da fonte.")
        if not loop and in_s + duration > source_duration + ASPECT_TOLERANCE:
            raise plan_error("A fonte da trilha de áudio não cobre a duração da trilha.")
        if not AUDIO_TRACK_GAIN_MIN_DB <= gain <= AUDIO_TRACK_GAIN_MAX_DB:
            raise plan_error("O ganho de cada trilha de áudio deve estar entre -60 e +12 dB.")
        if fade_in < 0 or fade_out < 0 or fade_in + fade_out > duration + ASPECT_TOLERANCE:
            raise plan_error("Os fades da trilha de áudio devem somar no máximo a duração da trilha.")
        points = _validate_gain_points(track.get("gain_points", []), duration)
        tracks.append(
            {
                "source_id": source_id,
                "role": role,
                "start_s": start,
                "end_s": end,
                "in_s": in_s,
                "out_s": _rounded(source_duration if loop else in_s + duration),
                "gain_db": gain,
                "loop": loop,
                "fade_in_s": fade_in,
                "fade_out_s": fade_out,
                "gain_points": points,
            }
        )
    return tracks


def _validate_gain_points(value: Any, track_duration: float) -> list[dict[str, float]]:
    """Valida os pontos de ganho de uma trilha: até 64, `t_s` estritamente crescente dentro da trilha e ganho em faixa."""

    items = require_array(value, "audio_tracks[].gain_points")
    if len(items) > MAX_AUDIO_TRACK_GAIN_POINTS:
        raise plan_error("A trilha de áudio excede o limite de pontos de ganho permitido.")
    points: list[dict[str, float]] = []
    for item in items:
        location = "audio_tracks[].gain_points[]"
        point = require_object(item, location)
        reject_unknown_fields(point, GAIN_POINT_FIELDS, location)
        t_s = _finite_number(point.get("t_s"), f"{location}.t_s")
        gain = _finite_number(point.get("gain_db"), f"{location}.gain_db")
        if t_s < 0 or t_s > track_duration + ASPECT_TOLERANCE:
            raise plan_error("Cada ponto de ganho deve estar dentro da duração da trilha de áudio.")
        if points and t_s <= points[-1]["t_s"]:
            raise plan_error("Os pontos de ganho devem estar em ordem estritamente crescente de t_s.")
        if not AUDIO_TRACK_GAIN_MIN_DB <= gain <= AUDIO_TRACK_GAIN_MAX_DB:
            raise plan_error("O ganho de cada ponto deve estar entre -60 e +12 dB.")
        points.append({"t_s": t_s, "gain_db": gain})
    return points


def _validate_layer_intervals(
    layers: list[dict[str, Any]], timeline_duration: float,
    source_map: dict[str, dict[str, Any]],
) -> None:
    """Confere intervalos globais e a mídia compatível com cada camada."""

    for layer in layers:
        if float(layer["end_s"]) > timeline_duration + ASPECT_TOLERANCE:
            raise plan_error("O intervalo da camada está fora da timeline.")
        if layer["type"] == "image":
            source = source_map.get(str(layer["source_id"]))
            if source is None or source["definition"]["kind"] != "image":
                raise plan_error("A camada de imagem deve usar uma fonte de imagem válida.")
        elif layer["type"] == "video":
            source = source_map.get(str(layer["source_id"]))
            if source is None or source["definition"]["kind"] != "video":
                raise plan_error("A camada de vídeo deve usar uma fonte de vídeo válida.")
            start = float(layer["in_s"])
            end = float(layer["out_s"])
            duration = source["metadata"].duration_seconds
            if start < 0 or end <= start or duration is None or end > duration + ASPECT_TOLERANCE:
                raise plan_error("O intervalo da camada de vídeo está fora da fonte.")
            if abs((end - start) - (float(layer["end_s"]) - float(layer["start_s"]))) > ASPECT_TOLERANCE:
                raise plan_error("A duração da camada de vídeo deve coincidir com seu intervalo na timeline.")


def _validate_ducking(value: Any) -> dict[str, float] | bool:
    """Valida `audio_processing.ducking`: `false` (sem ducking, o plano da 2.11.0) ou o objeto com os três campos opcionais.

    Devolve `False` ou o objeto com os padrões aplicados (`DUCKING_DEFAULTS`), que é o que o envelope mostra e o grafo
    lê. `true` e qualquer tipo fora de `false` ou objeto (texto, número, `null`) são recusados, sem ecoar o valor.
    """

    if value is False:
        return False
    if not isinstance(value, dict):
        raise plan_error("O campo audio_processing.ducking deve ser false ou um objeto com os campos do ducking.")
    reject_unknown_fields(value, DUCKING_FIELDS, "audio_processing.ducking")
    ducking: dict[str, float] = {}
    for name, default in DUCKING_DEFAULTS.items():
        number = default if name not in value else _finite_number(value[name], f"audio_processing.ducking.{name}")
        minimum, maximum = DUCKING_RANGES[name]
        if not minimum <= number <= maximum:
            raise plan_error(f"O campo audio_processing.ducking.{name} deve estar entre {minimum:g} e {maximum:g}.")
        ducking[name] = float(number)
    return ducking


def _validate_audio_processing(value: Any) -> dict[str, Any]:
    """Valida normalização, limiter e o ducking da música sob a fala (`_validate_ducking`, phase 19)."""

    if value is None:
        return DEFAULT_AUDIO_PROCESSING
    processing = require_object(value, "audio_processing")
    reject_unknown_fields(processing, AUDIO_PROCESSING_FIELDS, "audio_processing")
    normalize = processing.get("normalize_loudness", False)
    if not isinstance(normalize, bool):
        raise plan_error("A opção normalize_loudness deve ser booleana.")
    ducking = _validate_ducking(processing.get("ducking", False))
    _validate_filter(processing, "audio", "audio_processing")
    target = _finite_number(processing.get("target_lufs", -16), "audio_processing.target_lufs")
    if not -70 <= target <= 0:
        raise plan_error("O alvo de loudness deve estar entre -70 e 0 LUFS.")
    limiter_value = processing.get("limiter", DEFAULT_AUDIO_PROCESSING["limiter"])
    limiter = require_object(limiter_value, "audio_processing.limiter")
    reject_unknown_fields(limiter, LIMITER_FIELDS, "audio_processing.limiter")
    if not isinstance(limiter.get("enabled", False), bool):
        raise plan_error("A opção enabled do limiter deve ser booleana.")
    ceiling = _finite_number(limiter.get("ceiling_dbfs", -1), "audio_processing.limiter.ceiling_dbfs")
    if not -120 <= ceiling <= 0:
        raise plan_error("O teto do limiter deve estar entre -120 e 0 dBFS.")
    return {
        "normalize_loudness": normalize,
        "target_lufs": target,
        "limiter": {"enabled": limiter.get("enabled", False), "ceiling_dbfs": ceiling},
        "ducking": ducking,
        # Só aparece quando declarado, para o resultado dos planos sem filtro continuar o de antes.
        **({"filter": processing["filter"].strip()} if "filter" in processing else {}),
    }


def _validate_loaded_plan(
    root: Path,
    plan_path: Path,
    document: dict[str, Any],
    relative_plan_path: str = "plan.json",
) -> dict[str, Any]:
    """Valida um documento já lido e monta o resultado que alimenta CLI e renderização.

    `root` é sempre a raiz do trabalho: as fontes relativas do plano são resolvidas contra ela, também
    nos planos de `plans/<nome>/`. `relative_plan_path` só alimenta o envelope.
    """

    reject_unknown_fields(document, ROOT_FIELDS, "raiz")
    schema_version = document.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != PLAN_SCHEMA_VERSION
    ):
        raise plan_error(f"O plano deve usar schema_version {PLAN_SCHEMA_VERSION}.")
    aspect_ratio, max_full_width, letterbox = _validate_profile(document.get("profile"))
    cut_definitions, layer_definitions, text_styles, audio_processing = _validate_plan_structure(document)
    captions = (
        _validate_captions_structure(document["captions"], aspect_ratio, letterbox)
        if "captions" in document else None
    )
    font_layers = layer_definitions + ([{"type": "text", **captions["style"]}] if captions else [])
    resolved_font_files = _resolve_layer_fonts(font_layers)
    resolved_lut_files = _resolve_luts(root, document)
    source_map, source_records = _inspect_sources(root, document.get("sources"))
    _mark_tonemapped_sources(document, source_records)
    timeline_segments, timeline_duration = _validate_segments(
        document.get("segments"),
        source_map,
        cut_definitions,
        aspect_ratio,
    )
    _validate_layer_intervals(layer_definitions, timeline_duration, source_map)
    audio_tracks = (
        _validate_audio_tracks(document["audio_tracks"], source_map, timeline_duration)
        if "audio_tracks" in document else []
    )
    profile = _calculated_profile(aspect_ratio, max_full_width, source_records, timeline_segments)
    if letterbox and (crossings := _letterbox_warnings(layer_definitions, captions)):
        # Aditivo: ausente quando nenhuma caixa cruza a borda de uma faixa (como `unreadable_plans`).
        profile["letterbox_warnings"] = crossings
    result = {
        "plan_path": str(plan_path),
        "relative_plan_path": relative_plan_path,
        "schema_version": PLAN_SCHEMA_VERSION,
        "plan_sha256": canonical_sha256(document),
        "canonical_json": canonical_json(document),
        "source_count": len(source_records),
        "segment_count": len(timeline_segments),
        "cut_count": len(cut_definitions),
        "layer_count": len(layer_definitions),
        "profile": profile,
        "sources": source_records,
        "audio_processing": audio_processing,
        # Razão original do FFprobe para a grade da revisão; não entra no envelope ou hash públicos.
        "_video_frame_rates": {
            key: (item["metadata"].video_frame_rate_ratio, item["metadata"].video_frame_rate_invalid)
            for key, item in source_map.items()
        },
        "_resolved_font_files": resolved_font_files,
        # `.cube` resolvidos (`{caminho declarado: caminho absoluto}`) e a regra única de cor ativa (phase 21), privados
        # como o caminho de fonte; lidos pelo grafo, pela aprovação e pelo cache via `color_active`.
        "_resolved_lut_files": resolved_lut_files,
        "_color_active": _color_is_active(document, source_records),
        # Estilo normalizado (`shadow`/`outline`) por índice de `layers[]`, lido pelo grafo; privado
        # como o caminho de fonte: o envelope público lista só `layer_count`.
        "_text_styles": text_styles,
        "timeline": {
            "duration_seconds": timeline_duration,
            "segments": timeline_segments,
        },
    }

    if audio_tracks:
        # Aditivo (contrato da 2.2.1): a chave só existe quando o plano declara trilhas; plano sem elas devolve as
        # mesmas chaves de antes. Lida pelo grafo (`render/ffmpeg_graph.py`) e entra no `plan_sha256` pelo documento.
        result["audio_tracks"] = audio_tracks

    if captions is not None:
        mapped = _map_captions(captions, source_map, document["segments"], timeline_segments)
        result["captions"] = mapped
        # Contrato privado para o grafo: style completo com wrap=True e efeitos normalizados;
        # items na ordem do plano (índice público base 1), occurrences com tempos de timeline.
        # font é resolvido no mapa compartilhado _resolved_font_files; documento/hash intactos.
        result["_captions"] = {**captions, "occurrences": mapped["occurrences"]}
    return result


def load_validated_plan(workdir: str | Path | ResolvedPlan) -> tuple[dict[str, Any], dict[str, Any]]:
    """Lê e valida o plano uma única vez para impedir que o render use documento divergente.

    Aceita a raiz do trabalho (o `plan.json` da raiz, como na 2.2.1) ou um `ResolvedPlan` de `plans/<nome>/`.
    """

    plan = as_resolved_plan(workdir)
    plan_path, document = _read_plan(plan)
    return document, _validate_loaded_plan(plan.root, plan_path, document, plan.relative_plan_path)


def attach_ducking_speech(root: Path, document: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    """Com ducking ligado, lê a análise de silêncio das fontes de voz e põe a fala em tempo de timeline na validação.

    Só preview, full e a revisão chamam isto (`plan validate` e `approve` nunca leem a análise: o plano é válido sem ela).
    Sem `audio_processing.ducking` devolve a validação intacta, e o grafo e o hash são os da 2.11.0. Com ele, a fala fica
    em `validation["_ducking_speech"]`, chave privada como `_captions`: lista de `(início_s, fim_s)` em tempo da timeline,
    ordenada e unida (J e L já estão nas janelas de áudio). Mutação da validação recebida, que também é devolvida.

    Voz é toda fonte lida pelos segmentos não `mute` (`keep`, `replace`, `mix`) e pelas trilhas `audio_tracks` com
    `role: voice`; a fala de cada uma é o complemento do silêncio da análise (`speech.read_speech`) levado à timeline pelo
    mapa das legendas (`_source_to_timeline`), com a diferença de que faixa em `loop` conta e repete o recorte. Fonte de voz
    sem análise é `ANALYSIS_REQUIRED` e análise de outro tamanho ou duração é `ANALYSIS_STALE`, antes de qualquer gravação
    do chamador. `root` é a raiz do trabalho, onde fica `analysis/` (comum a todos os planos).
    """

    if not validation["audio_processing"]["ducking"]:
        return validation
    placements = _segment_placements(document["segments"], validation["timeline"]["segments"])
    for track in validation.get("audio_tracks", ()):
        if track["role"] == "voice":
            placements.setdefault(track["source_id"], []).append(
                _Placement(float(track["start_s"]), float(track["end_s"]), float(track["in_s"]), float(track["out_s"]), bool(track["loop"]))
            )
    records = {str(record["id"]): record for record in validation["sources"]}
    fragments: list[tuple[float, float]] = []
    for source_id in sorted(placements):
        record = records[source_id]
        speech = read_speech(root, source_id, int(record["size_bytes"]), record["duration_seconds"])
        fragments.extend(_source_to_timeline(placements[source_id], speech, include_loops=True))
    merged = _union_intervals(fragments)
    if len(merged) > MAX_DUCKING_SPEECH_RUNS:
        raise plan_error("A fala detectada excede o limite de trechos do ducking.")
    validation["_ducking_speech"] = [(_rounded(start), _rounded(end)) for start, end in merged]
    return validation


# --- Leitura única dos planos do trabalho (a raiz e `plans/<nome>/`) ---------------------------------------
# Fonte única da regra "source_id é do trabalho": a checagem de conflito dos comandos por plano e (passo 4)
# a proteção do `ui clean` leem os planos por aqui, sem laço próprio.


@dataclass(frozen=True)
class PlanSource:
    """Fonte declarada por um plano: id, arquivo resolvido contra a raiz e identidade física do arquivo."""

    source_id: str
    path: Path
    identity: tuple[Any, ...]


@dataclass(frozen=True)
class WorkdirPlans:
    """Resultado da leitura única dos planos do trabalho.

    `sources` mapeia o caminho relativo de cada plano legível (`plan.json` ou `plans/<nome>/plan.json`, a raiz
    primeiro e os extras em ordem de nome) às fontes que ele declara, já resolvidas contra a raiz; `unreadable`
    lista, na mesma ordem, os planos cujo `plan.json` existe mas não pôde ser lido ou tem alguma fonte malformada
    ou irresolúvel. Um `plan.json` ausente na raiz não é ilegível: simplesmente não consta.

    `partial_sources` guarda, para cada plano ilegível cujo JSON foi lido, as fontes que ainda resolvem. Elas NÃO
    entram na checagem de `SOURCE_ID_CONFLICT` (plano ilegível só avisa), mas quem protege arquivos de apagamento
    (`ui clean`, guardas do servidor) deve somá-las a `sources`: uma fonte com identidade provada continua em uso
    mesmo que outra fonte do mesmo plano esteja quebrada.
    """

    sources: dict[str, tuple[PlanSource, ...]]
    unreadable: tuple[str, ...]
    partial_sources: dict[str, tuple[PlanSource, ...]]


def _file_identity(path: Path) -> tuple[Any, ...]:
    """Identidade física do arquivo: `(st_dev, st_ino)`, igual para hard links e nunca por conteúdo (vídeo é grande).

    Quando o sistema de arquivos não informa `st_ino` (zero), cai para o caminho absoluto normalizado, que só
    trata como iguais dois caminhos idênticos; o pior caso é um falso conflito, nunca um conflito escondido.
    """

    metadata = os.stat(path)
    if metadata.st_ino:
        return ("file", metadata.st_dev, metadata.st_ino)
    return ("path", os.path.normcase(os.fspath(path)))


def _declared_sources(root: Path, document: dict[str, Any]) -> tuple[tuple[PlanSource, ...], bool]:
    """Lê as fontes declaradas por um plano já carregado, sem FFprobe nem validar o resto do plano.

    Devolve `(fontes, completo)`: todas as fontes cujo caminho resolve para arquivo regular local, mesmo quando outra
    fonte do plano é defeituosa, e se o plano está íntegro nesse aspecto. `completo` é falso com lista ausente ou
    vazia, item que não é objeto, id fora do padrão, ou caminho que não resolve ou não pode ser lido. Uma fonte com
    id inválido mas caminho que resolve entra com `source_id` vazio (só serve à proteção de arquivos, nunca à checagem
    de conflito, que ignora planos incompletos).
    """

    declared = document.get("sources")
    if not isinstance(declared, list) or not declared:
        return (), False
    found: list[PlanSource] = []
    complete = True
    for item in declared:
        if not isinstance(item, dict):
            complete = False
            continue
        source_id = item.get("id")
        if not is_source_id(source_id):
            complete = False
            source_id = ""
        try:
            path = _resolve_plan_source(root, item.get("path"))
            found.append(PlanSource(source_id=source_id, path=path, identity=_file_identity(path)))
        except (CliError, OSError):
            complete = False
    return tuple(found), complete


def read_workdir_plans(workdir: str | Path | ResolvedPlan) -> WorkdirPlans:
    """Lê uma única vez todos os planos do trabalho: o da raiz mais a listagem de `plans/`.

    A listagem vem primeiro e recusa com `WORKDIR_INVALID` (`plans/` ou entrada linkada, mais de 100 planos)
    antes de ler qualquer `plan.json` extra. Um plano ilegível ou com fonte defeituosa não bloqueia: vai para
    `unreadable` e as fontes dele que ainda resolvem ficam em `partial_sources`. Só `PLAN_INVALID` é tratado assim;
    erro do trabalho ou de `plans/` sobe como veio.
    """

    root = as_resolved_plan(workdir).root
    names = list_plan_names(root)
    entries: list[ResolvedPlan] = []
    root_plan = resolve_plan(root)
    if os.path.lexists(root_plan.plan):
        entries.append(root_plan)
    entries.extend(resolve_plan(root, name) for name in names)

    sources: dict[str, tuple[PlanSource, ...]] = {}
    partial: dict[str, tuple[PlanSource, ...]] = {}
    unreadable: list[str] = []
    for entry in entries:
        try:
            _, document = _read_plan(entry)
        except CliError as error:
            if error.code != "PLAN_INVALID":
                raise
            unreadable.append(entry.relative_plan_path)
            continue
        found, complete = _declared_sources(root, document)
        if complete:
            sources[entry.relative_plan_path] = found
        else:
            unreadable.append(entry.relative_plan_path)
            partial[entry.relative_plan_path] = found
    return WorkdirPlans(sources=sources, unreadable=tuple(unreadable), partial_sources=partial)


def check_source_ids(scan: WorkdirPlans) -> tuple[str, ...]:
    """Recusa `SOURCE_ID_CONFLICT` e devolve os planos ilegíveis (aviso) da leitura única dos planos.

    O `source_id` é do trabalho (proxies e cache da revisão são por id): o mesmo id apontando para arquivos
    de identidade diferente em planos diferentes é conflito, em qualquer plano escolhido por `--plan` ou na
    raiz. Toda ocorrência do id é comparada com as anteriores (não só a primeira), então um id repetido dentro
    de um plano não esconde o conflito com outro. Identidades diferentes só dentro do mesmo plano não são
    conflito aqui: é `PLAN_INVALID` na validação do plano. A mensagem cita só o id (já validado pelo padrão),
    nunca caminho. Só os planos legíveis (`scan.sources`) entram na comparação: plano ilegível só avisa, e as fontes
    parciais dele (`scan.partial_sources`) servem apenas à proteção de arquivos. Sem `plans/` só a raiz é lida e nada
    muda em relação à 2.2.1.

    Quem chama lê o `scan` antes de validar o plano (`read_workdir_plans`, que recusa `plans/` inseguro sem ler
    plano algum) e chama esta checagem depois, para `PLAN_INVALID` ter precedência sobre o conflito.
    """

    seen: dict[str, dict[tuple[Any, ...], set[str]]] = {}
    for relative, declared in scan.sources.items():
        for source in declared:
            by_identity = seen.setdefault(source.source_id, {})
            for identity, plans in by_identity.items():
                if identity != source.identity and plans != {relative}:
                    raise CliError(
                        code="SOURCE_ID_CONFLICT",
                        message=(
                            f"O source_id {source.source_id} aponta para arquivos diferentes entre os planos "
                            "do trabalho."
                        ),
                        exit_code=EXIT_CODES["STATE"],
                    )
            by_identity.setdefault(source.identity, set()).add(relative)
    return scan.unreadable


def unreadable_plans_field(unreadable: tuple[str, ...]) -> dict[str, list[str]]:
    """Campo aditivo `unreadable_plans` do envelope de sucesso; AUSENTE quando não há plano ilegível (contrato da 2.2.1)."""

    return {"unreadable_plans": list(unreadable)} if unreadable else {}


HDR_NOT_TONEMAPPED = "HDR_NOT_TONEMAPPED"
"""Código do aviso de fonte HDR sem tone mapping; fonte única do `plan validate`, do `render preview` e do `render full`."""


def hdr_warnings(sources: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    """Aviso `HDR_NOT_TONEMAPPED` com os `source_id` HDR sem tone mapping, ou lista vazia.

    Regra única do aviso (decisão 12 da phase 21): vale para qualquer lista de registros produzida por
    `_inspect_sources`, então o `plan validate` e os renders de preview e full a chamam sobre `validation["sources"]`.
    Desde a 2.17.0 a fonte HDR usada sem `input_lut` recebe tone mapping (`tonemap` verdadeiro no registro) e não avisa;
    avisa a que fica sem ele (`profile.hdr_tonemap: false` ou com `input_lut`), que sai convertida para 8 bits SDR direto
    e aparece lavada se a LUT não fizer a conversão.
    Ordem dos itens: a das fontes do plano; sem fonte HDR a lista é vazia e o envelope não ganha o campo.
    """

    items = [str(source["id"]) for source in sources if source.get("hdr") and not source.get("tonemap")]
    return [{"code": HDR_NOT_TONEMAPPED, "items": items}] if items else []


SOURCE_VFR = "SOURCE_VFR"
"""Código do aviso de fonte com taxa de quadros provavelmente variável (2.17.0)."""


def vfr_warnings(sources: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    """Aviso `SOURCE_VFR` com os `source_id` de taxa provavelmente variável (`media._is_variable_frame_rate`), ou vazio.

    A fonte continua aceita: o grafo usa a taxa média como constante, o que pode deixar cortes fora da grade e escorregar
    a sincronia em gravações longas de celular. `source normalize` converte para taxa constante.
    """

    items = [str(source["id"]) for source in sources if source.get("variable_frame_rate")]
    return [{"code": SOURCE_VFR, "items": items}] if items else []


def source_warnings(sources: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    """Todos os avisos sobre as fontes, na ordem fixa dos códigos (`HDR_NOT_TONEMAPPED`, `SOURCE_VFR`); fonte única dos
    envelopes de validate, preview e full."""

    return [*hdr_warnings(sources), *vfr_warnings(sources)]


def validate_plan(workdir: str | Path | ResolvedPlan) -> dict[str, Any]:
    """Valida o `plan.json` do plano, consulta fontes locais e retorna a timeline e o hash canônico.

    Antes de ler o plano recusa `plans/` inseguro (`WORKDIR_INVALID`); depois da validação dele checa o
    `source_id` contra os demais planos do trabalho (`SOURCE_ID_CONFLICT`) e acrescenta `unreadable_plans`
    só quando algum outro `plan.json` não pôde ser lido.
    """

    plan = as_resolved_plan(workdir)
    scan = read_workdir_plans(plan)
    _, result = load_validated_plan(plan)
    unreadable = check_source_ids(scan)
    public = {key: value for key, value in result.items() if not key.startswith("_")}
    # Aditivo: `warnings` só existe com fonte HDR ou girada; sem elas as chaves são as de antes
    # (`tests/test_plan_isolation.py`).
    warnings = source_warnings(result["sources"])
    return {**public, **({"warnings": warnings} if warnings else {}), **unreadable_plans_field(unreadable)}
