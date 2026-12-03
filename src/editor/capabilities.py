"""Contrato de descoberta local usado pelo comando ``capabilities``."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import dependencies
from .analysis.audio import MAX_AUDIO_WINDOW_SECONDS, MAX_AUDIO_WINDOWS
from .analysis import captions as caption_suggestions
from .analysis.transcript import MAX_TRANSCRIPTION_BYTES
from .analysis import cuts as cut_suggestions
from .plan import schema as caption_schema
from .contracts import CLI_VERSION, EXIT_CODES, CliError
# `APPROVAL_FIELDS` e `SOURCE_APPROVAL_FIELDS` são a allowlist estrutural que `verify_approval` aplica ao
# registro; o inventário a lê daqui para nunca divergir do que a full de fato aceita.
from .integrity.approval import (
    APPROVAL_BINDING_FIELDS,
    APPROVAL_BINDING_SCHEMA_VERSION,
    APPROVAL_FIELDS,
    FONT_APPROVAL_FIELDS,
    LUT_APPROVAL_FIELDS,
    SOURCE_APPROVAL_FIELDS,
    APPROVAL_SCHEMA_VERSION,
    MAX_APPROVAL_BYTES,
)
from .media import (
    ALPHA_LAYER_EXTENSIONS,
    ALPHA_LAYER_PIXEL_FORMATS,
    ALPHA_LAYER_PRORES_PROFILES,
    ALPHA_LAYER_VIDEO_CODECS,
    HEVC_PIXEL_FORMATS,
    HEVC_PROFILES,
    IGNORED_STREAM_CODEC_TYPES,
    IGNORED_STREAM_DISPOSITIONS,
    IMAGE_FORMATS,
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_SIZE_BYTES,
    MAX_SOURCE_DURATION_SECONDS,
    MAX_SOURCE_SIZE_BYTES,
    MAX_VIDEO_DIMENSION,
    OUTPUT_PIXEL_FORMAT,
    PLAN_AUDIO_SOURCE_EXTENSIONS,
    SOURCE_AUDIO_CODECS,
    SOURCE_VIDEO_CODECS,
    VIDEO_SOURCE_EXTENSIONS,
)
from .plan.schema import (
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
    AUDIO_TRACK_FIELDS,
    AUDIO_TRACK_GAIN_MAX_DB,
    AUDIO_TRACK_GAIN_MIN_DB,
    AUDIO_TRACK_ROLES,
    GAIN_POINT_FIELDS,
    MAX_AUDIO_TRACK_GAIN_POINTS,
    DUCKING_DEFAULTS,
    DUCKING_FIELDS,
    DUCKING_RANGES,
    MAX_AUDIO_TRACKS,
    CUT_TYPES,
    DEFAULT_MAX_FULL_WIDTH,
    DEFAULT_OUTLINE_COLOR,
    DEFAULT_REFRAME_INTERPOLATION,
    DEFAULT_REFRAME_ZOOM,
    DEFAULT_SHADOW_COLOR,
    DEFAULT_SHADOW_OPACITY,
    FIXED_CANVAS_DIMENSIONS,
    FULL_FALLBACK_WIDTH_ALIGNMENT,
    GRAIN_MAX,
    GRAIN_MIN,
    GRAIN_SEED,
    LETTERBOX_ASPECT_RATIO,
    LETTERBOX_BAND_FRACTION,
    FULL_WIDTH_ALIGNMENT,
    KEYFRAME_FIELDS,
    LANDSCAPE_ASPECT_RATIO,
    LAYER_FIT_MODES,
    LAYER_TYPES,
    MAX_CUT_DURATION_SECONDS,
    MAX_FULL_WIDTH_STEP,
    MAX_MAX_FULL_WIDTH,
    MAX_REFRAME_KEYFRAMES,
    MIN_MAX_FULL_WIDTH,
    MOTION_ZOOM_MAX,
    MOTION_ZOOM_MIN,
    OUTLINE_FIELDS,
    OUTLINE_REQUIRED_FIELDS,
    OUTLINE_WIDTH_MAX,
    OUTLINE_WIDTH_MIN,
    PLAN_SCHEMA_VERSION,
    PREVIEW_WIDTH_ALIGNMENT,
    REFRAME_INTERPOLATIONS,
    REFRAME_ZOOM_MAX,
    REFRAME_ZOOM_MIN,
    SHADOW_BLUR_MAX,
    SHADOW_BLUR_MIN,
    SHADOW_FIELDS,
    SHADOW_OFFSET_MAX,
    SHADOW_OFFSET_MIN,
    SHADOW_OPACITY_MAX,
    SHADOW_OPACITY_MIN,
    SHADOW_REQUIRED_FIELDS,
    SOURCE_KINDS,
    VIGNETTE_MAX,
    VIGNETTE_MAX_ANGLE_RAD,
    VIGNETTE_MIN,
)
from .analysis.audio import SILENCE_MIN_DURATION_SECONDS, SILENCE_THRESHOLD_DBFS
from . import normalize as source_normalize
from .plan import filters as plan_filters
from .plan.validation import (
    FONT_FILE_EXTENSIONS,
    HDR_NOT_TONEMAPPED,
    SOURCE_VFR,
    MAX_DUCKING_SPEECH_RUNS,
    MAX_LAYERS,
    MAX_PLAN_BYTES,
    MAX_SEGMENTS,
    MAX_TIMELINE_DURATION_SECONDS,
)
from .render import loudness
from .render.live import (
    LIVE_AUDIO_BITRATE,
    LIVE_KEYFRAME_INTERVAL_S,
    LIVE_MOVFLAGS,
    LIVE_VIDEO_CRF,
    LIVE_VIDEO_ENCODER,
    LIVE_VIDEO_PRESET,
    LIVE_VIDEO_TUNE,
    RESOLUTION_DIVISORS,
    RESOLUTIONS,
    SCRUB_JPEG_QUALITY,
    SCRUB_TIMEOUT_S,
    SOURCE_MAX_SIDE,
    SOURCE_VIEW_KINDS,
)
from .render.chunks import MAX_PARALLEL_CHUNKS, MIN_CHUNK_S
from .render.preview import (
    CPU_ENCODER_PRESET,
    CPU_VIDEO_ENCODER,
    DEFAULT_QUALITY,
    GPU_ENCODER_PRESET,
    GPU_MAX_VIDEO_INPUTS,
    MAX_PREVIEW_DIMENSION,
    PROXY_CHOICES,
    QUALITY_CHOICES,
    QUALITY_PRESETS,
)
from .render.subtitles import SUBTITLE_FORMATS
from .render.proxy import (
    PROXY_ALPHA_ENCODER,
    PROXY_ALPHA_PIXEL_FORMAT,
    PROXY_ALPHA_PROFILE,
    PROXY_CRF,
    PROXY_GOP,
    PROXY_GPU_CQ,
    PROXY_GPU_ENCODER,
    PROXY_GPU_PRESET,
    PROXY_MAX_HEIGHT,
    PROXY_MAX_WIDTH,
    PROXY_PARAMETERS_VERSION,
    PROXY_PIXEL_FORMAT,
    PROXY_PRESET,
    PROXY_VIDEO_ENCODER,
)
from .render.windows import (
    END_SLACK_S,
    MAX_VIDEO_INPUTS,
    MAX_WINDOWS_PER_SOURCE,
    MERGE_GAP_S,
    MIN_READ_REDUCTION,
)
from .ui.instance import (
    CLEAN_ERROR_CODES,
    LIFECYCLE_LOCK_NAME,
    PRESENCE_DATA_SUFFIX,
    PRESENCE_HEX_CHARS,
    PRESENCE_PREFIX,
    start_lock_wait_s,
)
from .ui.limits import (
    BODY_MAX_BYTES,
    COOKIE_PREFIX,
    CONTENT_SECURITY_POLICY,
    HOST,
    IDLE_TIMEOUT_S,
    MAX_PROCESSES_PER_SESSION,
    PRELOAD_AHEAD_WINDOWS,
    PRELOAD_BACKGROUND_SLOTS,
    PRELOAD_BEHIND_WINDOWS,
    PRELOAD_IDLE_TICK_S,
    PRELOAD_RETRY_S,
    PRELOAD_TICK_S,
    PROCESS_KINDS,
    QUERY_MAX_BYTES,
    REFERRER_POLICY,
    REGISTRY_NAME,
    REVIEW_AUDIO_PREROLL_PACKETS,
    REVIEW_CACHE_CEILING_BYTES,
    SERVER_LOG_CEILING_BYTES,
    SERVER_LOG_NAME,
    SESSION_ACTIVE_S,
    SESSION_LIMIT,
    START_TIMEOUT_S,
    STOP_TIMEOUT_S,
    STREAM_FIRST_BYTE_TIMEOUT_S,
    STREAM_STALL_TIMEOUT_S,
    TOKEN_BYTES,
)
from .ui.server import ROUTES as UI_ROUTES, status_for as ui_status_for
from .ui.review import (
    AUTO_PROXY_PARALLEL_CPU,
    AUTO_PROXY_PARALLEL_GPU,
    CACHE_DIRECTORY,
    CEILING_DISCARD_ORDER,
    FOREGROUND_SLOT_WAIT_S,
    GPU_COOLDOWN_S,
    PRESSURE_DISCARD_ORDER,
    REVIEW_WINDOW_SECONDS,
    SERVED_WINDOW_GRACE_S,
)
from .workdir import (
    INIT_DIRECTORY_PATHS,
    MAX_PLANS,
    PLANS_DIRECTORY,
    PROXY_DIRECTORY,
    RESERVED_WINDOWS_NAMES,
    SOURCE_ID_PATTERN,
)

def default_model_root() -> Path:
    """Seleciona o diretório de modelos configurado ou o padrão local do repositório."""

    configured = os.environ.get("EDITOR_MODEL_DIR")
    if configured:
        return Path(configured)

    working_directory = Path.cwd() / "models"
    if working_directory.exists():
        return working_directory
    return Path(__file__).resolve().parents[2] / "models"


def _combine_statuses(*statuses: str) -> str:
    """Propaga o pior estado de dependências sem transformar ausência em falso suporte."""

    if all(status == "available" for status in statuses):
        return "available"
    if any(status == "unsupported" for status in statuses):
        return "unsupported"
    return "missing"


def choose_recommendation(models: dict[str, Any], cuda_status: str) -> dict[str, Any]:
    """Escolhe dispositivo e modelo somente entre recursos locais já validados."""

    available = set(models["available"])
    if cuda_status == "available" and "small" in available:
        return {
            "status": "recommended",
            "device": "cuda",
            "model": "small",
            "reason": "CUDA e o modelo small estão disponíveis localmente",
        }
    if "base" in available:
        return {
            "status": "recommended",
            "device": "cpu",
            "model": "base",
            "reason": "CPU é o baseline local e o modelo base está disponível",
        }
    if "tiny" in available:
        return {
            "status": "recommended",
            "device": "cpu",
            "model": "tiny",
            "reason": "tiny é o fallback local determinístico disponível",
        }
    if "small" in available:
        return {
            "status": "recommended",
            "device": "cpu",
            "model": "small",
            "reason": "small é o único modelo local disponível e será executado em CPU",
        }
    return {
        "status": "missing",
        "device": "cpu",
        "model": None,
        "reason": "nenhum modelo Whisper local válido foi encontrado",
    }


def _cuda_dependency(
    gpu: dict[str, Any],
    whisper: dict[str, Any],
    runtime: dict[str, Any],
) -> dict[str, Any]:
    """Classifica CUDA somente quando hardware, backend e runtime local estão prontos."""

    if gpu["status"] != "available":
        return {
            "status": gpu["status"],
            "reason": "GPU NVIDIA não foi detectada ou não respondeu à sondagem local",
            "runtime": runtime,
        }
    if whisper["status"] == "available":
        if runtime["status"] == "available":
            return {
                "status": "available",
                "reason": "GPU NVIDIA, backend Whisper e runtime CUDA local estão disponíveis",
                "runtime": runtime,
            }
        return {
            "status": runtime["status"],
            "reason": "o runtime CUDA local não está utilizável pelo backend de transcrição",
            "runtime": runtime,
        }
    return {
        "status": whisper["status"],
        "reason": "backend Whisper local é necessário para usar CUDA na transcrição",
        "runtime": runtime,
    }


def _operation(status: str, requires: list[str], reason: str) -> dict[str, Any]:
    """Cria o registro uniforme de uma operação e suas dependências observadas."""

    return {"status": status, "requires": requires, "reason": reason}


def _canvas_capabilities() -> dict[str, Any]:
    """Descreve o canvas de full e preview de cada proporção aceita (phase 5, F3).

    As proporções fixas (9:16, 1:1, 4:5) saem de `schema.FIXED_CANVAS_DIMENSIONS` e o 16:9 é
    descrito pela regra vigente (largura da primeira fonte de vídeo, sem upscale, limitada por
    `profile.max_full_width` na full e por `MAX_PREVIEW_DIMENSION` na preview). Nada é copiado
    como literal: o inventário e a validação leem as mesmas constantes, na ordem de `ASPECT_RATIOS`.
    """

    canvas: dict[str, Any] = {}
    for aspect_ratio in ASPECT_RATIOS:
        if aspect_ratio == LANDSCAPE_ASPECT_RATIO:
            canvas[aspect_ratio] = {
                "kind": "source_width",
                "reference": "first_video_source",
                "upscale": False,
                "full": {
                    "max_width": "profile.max_full_width",
                    "max_width_default": DEFAULT_MAX_FULL_WIDTH,
                    # A full alinha a 16 (canvas legado, mantido enquanto a checagem do MP4 o
                    # aceita) e a 32 onde o canvas legado seria recusado (1200 vira 1184x666).
                    "width_alignment": FULL_WIDTH_ALIGNMENT,
                    "width_alignment_fallback": FULL_FALLBACK_WIDTH_ALIGNMENT,
                },
                "preview": {
                    "max_width": MAX_PREVIEW_DIMENSION,
                    "width_alignment": PREVIEW_WIDTH_ALIGNMENT,
                },
            }
            continue
        fixed = FIXED_CANVAS_DIMENSIONS[aspect_ratio]
        canvas[aspect_ratio] = {
            "kind": "fixed",
            "full": {"width": fixed["full"][0], "height": fixed["full"][1]},
            "preview": {"width": fixed["preview"][0], "height": fixed["preview"][1]},
        }
    return canvas


def _source_id_capabilities() -> dict[str, Any]:
    """Descreve o `source_id`: padrão e nomes reservados do Windows lidos de `workdir.py`, que a CLI e o plano usam.

    A CLI recusa com `ARGUMENT_INVALID` (`--source-id`, nome derivado do arquivo) e o `plan.json`, com `PLAN_INVALID`;
    nenhuma das duas bordas grava nada. O nome de plano segue a mesma regra (`plan_selection`).
    """

    return {
        "pattern": SOURCE_ID_PATTERN.pattern,
        "reserved_names": sorted(RESERVED_WINDOWS_NAMES),
        "errors": ["ARGUMENT_INVALID", "PLAN_INVALID"],
    }


def _ui_plan_selection_capabilities() -> dict[str, Any]:
    """Descreve a escolha de plano na interface (phase 12, 2.4.0): por página, opcional em cada rota e nunca na URL.

    As rotas que aceitam `plan` saem da allowlist do servidor (`ui.server.ROUTES`: `query_optional` e `body_optional`), o
    status dos erros sai da tabela do servidor (`status_for`) e o nome é o de `--plan` (`plan_selection.name_pattern`), validado
    por `validate_plan_name` antes de qualquer acesso ao disco e só válido se estiver em `list_plan_names`. Sem `plan` as
    rotas são as da 2.3.0, na raiz; `ui start`, `ui stop` e `ui clean` não recebem plano.
    """

    errors = ["PLAN_NAME_INVALID", "PLAN_NOT_FOUND"]
    return {
        "scope": "per_page",
        "in_url": False,
        "default": "plan.json",
        "param": "plan",
        "query_routes": sorted(route.path for route in UI_ROUTES if "plan" in route.query_optional),
        "body_routes": sorted(route.path for route in UI_ROUTES if "plan" in route.body_optional),
        "lease_routes_follow_lease": True,
        "name_checks": ["validate_plan_name_before_disk", "listed_in_plans_folder"],
        "name_pattern": SOURCE_ID_PATTERN.pattern,
        "reserved_names": sorted(RESERVED_WINDOWS_NAMES),
        "max_plans": MAX_PLANS,
        "state_fields": ["plan_name", "plans", "plans_error"],
        "invalid_plan": "listed_as_invalid_without_review_or_approval",
        "legacy_slots": "per_kind_and_plan_within_session_ceiling",
        "preference": "last_plan_per_workdir",
        "commands_without_plan": ["ui start", "ui stop", "ui clean"],
        "errors": errors,
        "http_status": {
            code: ui_status_for(CliError(code=code, message="", exit_code=EXIT_CODES["ARGUMENT"])) for code in errors
        },
    }


def _plan_selection_capabilities() -> dict[str, Any]:
    """Descreve `--plan`: escolhe um plano de `plans/<nome>/` nos comandos que leem ou gravam por plano.

    Padrão, local, regra de nome, teto de planos e erros são lidos das constantes de `workdir.py` que o
    resolvedor usa. Sem `--plan` vale o `plan.json` da raiz e o comportamento é o da 2.2.1. Cada plano tem
    os próprios `approval.json`, `preview.mp4` e `full.mp4` ao lado do `plan.json`; `.tmp/`, `analysis/`, `frames/`
    e `proxy/` são da raiz e compartilhados, e as fontes relativas são resolvidas contra a raiz do trabalho. O `source_id`
    é do trabalho: o mesmo id com arquivo diferente entre planos recusa o comando com `SOURCE_ID_CONFLICT`,
    com ou sem `--plan`; um `plan.json` ilegível em outra pasta só avisa em `unreadable_plans`, campo do envelope
    que não existe quando não há aviso. A interface escolhe o plano por página, sem `--plan`
    (`operations.ui.plan_selection`, `_ui_plan_selection_capabilities`).
    """

    return {
        "flag": "--plan",
        "commands": ["plan validate", "approve", "render preview", "render full", "render captions", "proxy build"],
        "optional": ["workdir", "plan"],
        "default": "plan.json",
        "location": f"{PLANS_DIRECTORY}/<name>/plan.json",
        "name_pattern": SOURCE_ID_PATTERN.pattern,
        "reserved_names": sorted(RESERVED_WINDOWS_NAMES),
        "max_plans": MAX_PLANS,
        "per_plan_artifacts": ["approval.json", "preview.mp4", "full.mp4"],
        # Pastas da raiz que todos os planos compartilham: as de primeiro nível do `init` (`.tmp`, `analysis`, `frames`)
        # e o cache `proxy/`; lidas das constantes de `workdir.py`.
        "shared_with_root": sorted({*(path for path in INIT_DIRECTORY_PATHS if "/" not in path), PROXY_DIRECTORY}),
        "errors": ["PLAN_NAME_INVALID", "PLAN_NOT_FOUND", "WORKDIR_INVALID", "SOURCE_ID_CONFLICT"],
        "envelope_fields_when_present": ["unreadable_plans"],
    }


_APPROVE_ENVELOPE_FIELDS = ("artifact_path", "relative_artifact_path", "approved_at", "plan_sha256", "sources")
"""Campos de `data` do `approve` sem vínculos; o registro v3 (texto ou cor) soma `fonts` e `luts`."""


def _approval_capabilities(status: str) -> dict[str, Any]:
    """Descreve a aprovação (phase 7): plano e fontes, sem preview, pela CLI ou pelo botão da interface.

    `schema_version` e `record_fields` são os do registro v2 (plano sem texto nem cor ativa, o da 2.13.0). `binding` descreve
    o registro v3 da phase 21, só de plano com texto, LUT, look ou fonte de vídeo em faixa cheia: soma o SHA-256 de cada fonte
    tipográfica (`fonts`) e de cada `.cube` (`luts`); um registro v2 de plano que exige a v3 é `APPROVAL_STALE`, uma vez.

    Lê a versão e a allowlist estrutural de `integrity/approval.py` (as mesmas de `verify_approval`).
    O registro v1 (que vinculava `preview_sha256`) é obsoleto: a versão atual o recusa com
    `APPROVAL_STALE`, e as versões obsoletas saem de `APPROVAL_SCHEMA_VERSION`, não de um literal. O botão da
    interface aprova o plano exibido (raiz ou `plans/<nome>/`) e grava só no `approval.json` dele.
    """

    return {
        **_operation(
            status,
            ["ffprobe"],
            "aprovação local vinculada aos hashes do plano e das fontes, sem preview",
        ),
        "schema_version": APPROVAL_SCHEMA_VERSION,
        "obsolete_versions": list(range(1, APPROVAL_SCHEMA_VERSION)),
        "record_fields": sorted(APPROVAL_FIELDS),
        "source_fields": sorted(SOURCE_APPROVAL_FIELDS),
        "max_record_bytes": MAX_APPROVAL_BYTES,
        "binds": ["plan_sha256", "sources"],
        "binding": {
            "schema_version": APPROVAL_BINDING_SCHEMA_VERSION,
            "record_fields": sorted(APPROVAL_BINDING_FIELDS),
            "font_fields": sorted(FONT_APPROVAL_FIELDS),
            "lut_fields": sorted(LUT_APPROVAL_FIELDS),
            "binds": ["fonts", "luts"],
            "envelope_fields": sorted([*_APPROVE_ENVELOPE_FIELDS, "fonts", "luts"]),
            "applies_when": ["text_layer", "captions", "input_lut", "look", "full_range_source"],
        },
        "requires_preview": False,
        "preview_sha256": "removed",
        "envelope_fields": list(_APPROVE_ENVELOPE_FIELDS),
        "channels": ["cli", "ui"],
        "release_gate": {
            "operation": "render_full",
            "verifies": ["plan_sha256", "sources"],
            "ignores": ["preview.mp4", "quality"],
            "stale": "APPROVAL_STALE",
            "required": "APPROVAL_REQUIRED",
        },
        "ui": {
            "binds_loaded_version": ["plan_sha256", "sources_fingerprint"],
            "changed": "APPROVAL_PLAN_CHANGED",
            "writes_on_refusal": False,
            # Phase 12: aprova o plano da página, como a CLI com `--plan`; o conflito de `source_id` e `plans/` inseguro
            # recusam antes de gravar, em qualquer plano (a raiz inclusive).
            "per_plan": True,
            "writes_only": "approval.json of the displayed plan",
            "refuses_before_write": ["SOURCE_ID_CONFLICT", "WORKDIR_INVALID"],
        },
    }


def _ui_capabilities(status: str, requires: list[str]) -> dict[str, Any]:
    """Descreve interface, revisão temporária, comandos, resoluções e tetos compartilhados.

    Número, lista e texto de contrato são lidos das constantes que o servidor e o núcleo de render usam
    (`ui/limits.py` e `render/live.py`), então o inventário não diverge do que roda. Os `states` dos
    comandos e os códigos de erro são os textos públicos de `ui/instance.py` e do servidor;
    `tests/test_capabilities.py` confere que cada um existe no código.
    """

    return {
        **_operation(
            status,
            requires,
            "interface local de revisão: player ao vivo da montagem, timeline, modo Fonte, cópia de trecho para a IA e aprovação",
        ),
        "commands": {
            "start": {
                "command": "ui start",
                "required": [],
                "optional": ["workdir", "no_open"],
                "states": ["started", "running"],
                "envelope_fields": ["state", "url", "pid", "port"],
                "opens_browser": "unless_no_open",
                "reuses_running_instance": True,
                "url_carries_token": True,
                # Phase 10, passo 5b (E9, A12): registro apagado com servidor vivo (`instance.presence`): o órfão é encerrado
                # depois da prova de identidade e sobe um novo (`started`), nunca um segundo servidor; posse mantida sem a prova
                # é `UI_START_FAILED`, sem encerrar nada nem subir servidor.
                "retires_orphan_without_registry": True,
                "errors": ["WORKDIR_INVALID", "UI_START_FAILED", "ARGUMENT_INVALID"],
            },
            "stop": {
                "command": "ui stop",
                "required": [],
                "optional": ["workdir"],
                "states": ["stopped", "not_running"],
                "envelope_fields": ["state"],
                "terminates_ffmpeg_children": True,
                # Phase 10, passo 5b (E9, A11): acha o servidor vivo pela posse quando o registro some e só o encerra com a
                # identidade provada pela porta; posse mantida sem a prova é `UI_STOP_FAILED`, sem encerrar nada.
                "works_without_registry": True,
                "errors": ["WORKDIR_INVALID", "UI_STOP_FAILED", "ARGUMENT_INVALID"],
            },
            # Phase 9, passo 7 (A10 a A12): limpeza explícita do cache da revisão. Estados, campos e códigos vêm de
            # `ui/instance.py` (`clean_ui`, `CLEAN_ERROR_CODES`); o que ela nunca toca é o contrato da spec (decisão 6).
            "clean": {
                "command": "ui clean",
                "required": [],
                "optional": ["workdir"],
                "states": ["cleaned", "empty"],
                "envelope_fields": ["state", "files", "bytes", "preserved"],
                # `unreadable_plans`: caminhos relativos dos `plan.json` ilegíveis; o campo não existe sem aviso.
                "envelope_fields_when_present": ["unreadable_plans"],
                "removes": f".tmp/{CACHE_DIRECTORY}",
                "never_touches": [
                    "sources", "plan.json", "plans/", "approval.json", "preview.mp4", "full.mp4", "proxy/",
                ],
                # Protege a união das fontes de todos os planos; `plans/` linkado ou com mais de MAX_PLANS planos recusa
                # com `UI_CLEAN_UNSAFE`, também sem cache.
                "protects_sources_of": ["plan.json", "plans/<name>/plan.json"],
                "requires_interface_stopped": True,
                # Viva é: a instância registrada responde pela porta, ou outro processo mantém a posse do servidor
                # (`instance.presence`), que independe do registro e da resposta HTTP.
                "interface_alive_when": ["registered_instance_answers", "server_presence_held"],
                "shares_lifecycle_lock_with": ["ui start"],
                "unproven_entries": {
                    "quarantined_files": "preserved_and_counted",
                    "anything_else": "refused_without_deleting",
                },
                "errors": ["WORKDIR_INVALID", *CLEAN_ERROR_CODES, "ARGUMENT_INVALID"],
            },
        },
        "host": HOST,
        "port": "free",
        "instance": {
            "per_workdir": 1,
            "registry": f".tmp/{REGISTRY_NAME}",
            # Phase 15 (D6): log de diagnóstico do servidor em `.tmp`, com uma geração anterior (`<arquivo>.1`); só etapa,
            # código de saída e motivo, sem caminho, token nem dado pessoal. Valores de `ui/limits.py`.
            "diagnostic_log": {
                "file": f".tmp/{SERVER_LOG_NAME}",
                "previous_generation": f".tmp/{SERVER_LOG_NAME}.1",
                "ceiling_bytes": SERVER_LOG_CEILING_BYTES,
                "max_total_bytes": 2 * SERVER_LOG_CEILING_BYTES,
                "rotation": "replaces_previous_generation_when_next_line_does_not_fit",
                "rotation_scope": "tmp_pinned_by_handle_ancestors_proven_names_proven_regular_without_link_hardlink_junction_or_reparse_point_else_line_dropped",
                "interrupted_window_line": ["stage", "ffmpeg_exit_code", "reason"],
                "reasons": ["saida_ffmpeg", "preempcao", "abandono", "validacao_publicacao"],
            },
            "start_timeout_s": START_TIMEOUT_S,
            "stop_timeout_s": STOP_TIMEOUT_S,
            # Phase 9, passo 7 (A12): o servidor mantém aberto, enquanto vive, um mutex nomeado do sistema; é a prova de que
            # ele está vivo que não depende do registro. Objeto do sistema, e não arquivo, para não prender a pasta do trabalho
            # (renomeá-la com a interface aberta segue permitido), e nomeado pela identidade do diretório (volume e índice do
            # arquivo), não pelo caminho, para sobreviver a essa renomeação. Mover para outro volume muda a identidade.
            # Phase 10, passo 5b (E9): ao lado do mutex o servidor mantém um mapeamento nomeado com pid, porta e identidade da
            # instância (sem o token), com o mesmo ciclo de vida; `ui stop` e `ui start` o leem para achar o servidor sem o
            # registro e só encerram o que `probe` confirma pela porta. `ui clean` consulta a existência da posse.
            "presence": {
                "held_by": "server_process",
                "mechanism": "named_kernel_mutex",
                "platform": "windows",
                "scope": "login_session",
                "name": f"{PRESENCE_PREFIX}<sha256 of the workdir identity, {PRESENCE_HEX_CHARS} hex>",
                "identity": "volume_serial_and_file_index",
                "survives_rename_in_same_volume": True,
                "other_volume": "not_matched",
                "released": "when_the_process_ends",
                "opens_nothing_in_the_workdir": True,
                "consulted_by": ["ui start", "ui stop", "ui clean"],
                # Fora do Windows (2.26.0+): o mesmo contrato por `flock` exclusivo num arquivo de mesmo nome na pasta privada
                # do usuário (`instance.posix_lock_directory`), fora do trabalho; o arquivo carrega também o registro.
                "posix": {
                    "mechanism": "flock_on_private_user_file",
                    "directory": "<system tmp>/editor-ui-<uid>, mode 0700",
                    "identity": "device_and_inode",
                    "data": "same_file_read_only_while_locked",
                    "released": "when_the_process_ends",
                    "opens_nothing_in_the_workdir": True,
                },
                "data": {
                    "mechanism": "named_file_mapping",
                    "name": f"{PRESENCE_PREFIX}<sha256 of the workdir identity, {PRESENCE_HEX_CHARS} hex>{PRESENCE_DATA_SUFFIX}",
                    "fields": ["pid", "port", "instance_id"],
                    "carries_token": False,
                    "consulted_by": ["ui start", "ui stop"],
                    "terminates_only_after": "probe_confirms_identity_and_pid",
                    "held_without_proof": "refused_without_terminating",
                },
            },
            # Phase 9, passo 7 (P1): uma trava só para `ui start` e `ui clean`, em `.tmp` do trabalho.
            "lifecycle_lock": {
                "file": f".tmp/{LIFECYCLE_LOCK_NAME}",
                "shared_by": ["ui start", "ui clean"],
                "orphan": "recovered_when_the_holder_pid_is_gone",
                "interrupted_recovery_leftover": "swept_by_exact_name_on_the_next_lock",
                "start_waits_s": start_lock_wait_s(),
                "clean_waits_s": 0,
            },
        },
        # Escrita editorial: a aprovação e, desde a 2.20.0 (P7), só o texto de uma legenda do plano exibido; derivados
        # descartáveis são descritos em `review`. O agente relê o `plan.json` antes de editá-lo, porque o humano pode ter
        # corrigido uma legenda na revisão (o hash do plano muda e a aprovação fica desatualizada).
        "read_only": False,
        "writes": ["approval.json", "plan.json"],
        "caption_edit": {
            "route": "/api/captions/text",
            "writes_only": "captions.items[].text of the displayed plan",
            "requires_shown_plan_sha256": True,
            "max_text_chars": caption_schema.MAX_CAPTION_TEXT_CHARS,
            "conflict": "PLAN_CHANGED",
            "atomic": True,
            "invalidates_approval": True,
            "agent_must_reread_plan": True,
        },
        "resolutions": {
            "allowed": list(RESOLUTIONS),
            "divisors": dict(RESOLUTION_DIVISORS),
            "rounding": "down_to_even",
            "reference": "full_canvas",
            "reads": {"full": "originals", "fractions": "valid_proxy_else_original"},
            "builds_proxy": True,
            "text_scaling": "proportional_to_width",
        },
        "review": {
            "window_seconds": REVIEW_WINDOW_SECONDS,
            # Padrão do estado e do bootstrap do player; preferência explícita válida prevalece.
            "default_resolution": "1/2",
            "cache_directory": f".tmp/{CACHE_DIRECTORY}",
            "temporary": True,
            # Phase 9, passo 5: o servidor prepara o episódio inteiro em segundo plano (antes: cursor e uma janela adiante).
            "preparation": "episode_preload_around_cursor",
            # Phase 9, passo 3: janelas e proxies automáticos persistem em `cache_directory` entre aberturas.
            "retention": "persistent_content_keyed",
            "retention_note": (
                "janelas chaveadas pelo conteúdo e proxies automáticos sobrevivem ao fechamento das páginas e ao "
                "`ui stop`; alterar o plano refaz só as janelas cujo conteúdo mudou, fonte alterada ou checksum "
                "divergente refaz o derivado, `.part` de encerramento forçado é descartado na reabertura e o áudio "
                "contínuo do episódio inteiro também é um derivado persistido (`audio_cache`, chave do áudio, entregue do "
                "disco); acima do teto por trabalho (`cache_ceiling`) só se descarta o que a "
                "versão exibida não usa, e sob pressão de disco (`disk_pressure`) o descarte vai além, sem nunca tocar "
                "no que está sendo lido, sempre na ordem descrita; só o comando `ui clean`, com a interface parada, "
                "apaga o cache inteiro"
            ),
            # Quanto a janela que `video()` acabou de devolver fica fora de qualquer descarte (N3 do passo 6).
            "served_window_grace_s": SERVED_WINDOW_GRACE_S,
            # Phase 9, passo 6 (A8): teto por trabalho do cache, aplicado a cada derivado publicado. Valores de
            # `ui/limits.py` (`REVIEW_CACHE_CEILING_BYTES`) e de `ui/review.py` (`CEILING_DISCARD_ORDER`).
            "cache_ceiling": {
                "bytes": REVIEW_CACHE_CEILING_BYTES,
                "scope": "workdir",
                "counts": ["published_derivatives", "in_preparation", "quarantine", "marker", "manifest"],
                "applied": "after_each_published_derivative",
                "discard_order": list(CEILING_DISCARD_ORDER),
                "never_discarded": ["displayed_version", "being_read", "just_published", "just_returned_window",
                                    "ceded_source", "not_proven_own"],
                "above_ceiling": "kept_when_only_the_displayed_version_remains",
            },
            # Pressão de disco real (A9): a escrita sem espaço descarta mais, nunca o que está sendo lido, e sem nada
            # descartável para com erro seguro, sem derivado parcial. Ordem de `ui/review.py` (`PRESSURE_DISCARD_ORDER`).
            "disk_pressure": {
                "discard_order": list(PRESSURE_DISCARD_ORDER),
                "never_discarded": ["being_read", "just_returned_window", "ceded_source", "not_proven_own"],
                "nothing_discardable": "safe_error_without_partial_derivative",
            },
            "cache_key": "window_content",
            "audio_cached": True,
            # Phase 9, passo 8b (P21): o áudio contínuo do episódio inteiro é codificado uma vez pela pré-carga, desde a origem,
            # e a rota o entrega do disco de qualquer ponto. Valores das constantes de `ui/limits.py` e `ui/review.py`.
            "audio_cache": {
                "format": "fragmented_mp4_aac_m4a",
                "key": "audio_content",
                "key_ignores": ["video_only_changes", "layers", "resolution", "frame_rate"],
                "scope": "whole_episode_one_pass_from_origin",
                "graph": "same_as_full_with_static_gain_and_limiter_from_origin",
                "priming": "single",
                "generated_by": "preload_second_background_slot",
                "generation_yields_to_cursor": "returns_to_queue_and_restarts",
                "served_from": "disk_any_point_without_ffmpeg",
                "preroll_packets": REVIEW_AUDIO_PREROLL_PACKETS,
                "fragment_map": "tfdt_read_from_file",
                "headers": ["X-Editor-First-Frame", "X-Editor-Audio-Origin-Frame", "X-Editor-Priming-Samples",
                            "X-Editor-Priming-Time-Base", "X-Editor-Codec", "X-Editor-Cache"],
                "past_last_packet": "204",
                "fallback": "cursor_stream_while_not_ready_or_not_intact",
                "integrity": ["manifest_entry", "sha256_before_serving", "fragment_structure_before_publishing"],
                "counted_in_ceiling": True,
                "discard_groups": ["unused_audio", "displayed_audio"],
                "removed_by": "ui clean",
            },
            # Phase 15 (D2, D5, D14): o ganho estático de normalização da timeline, medido em malha fechada e igual na full,
            # na preview e na revisão. Valores de `render/loudness.py` e `ui/review.py`.
            "gain_cache": {
                "format": "json_gain_file",
                "key": "audio_content_with_target",
                "scope": "whole_timeline_one_static_gain",
                "valid_range_db": [loudness.AUDIO_GAIN_MIN_DB, loudness.AUDIO_GAIN_MAX_DB],
                "invalid_value": "refused_and_remeasured_never_a_filter",
                "measured_by": "preload_first_task",
                "measurement_slot": "session_ffmpeg_slot_not_secondary_single",
                "max_corrections": loudness.MAX_CORRECTIONS,
                "audio_until_measured": "muted_204",
                "integrity": ["manifest_entry", "sha256", "range_and_type_validation"],
                "counted_in_ceiling": True,
                "discard_groups": ["unused_gains", "displayed_gains"],
                "no_space_nothing_discardable": "ui_safe_error_cli_full_uses_value_in_memory",
                "removed_by": "ui clean",
            },
            "legacy_cache": "discarded_if_provably_own_else_refused",
            "video": "fragmented_mp4_windows",
            "audio": "continuous_fragmented_mp4",
            "automatic_proxy": True,
            "proxy_full": "originals",
            "legacy_proxy_without_checksum": "original",
            # Vagas de FFmpeg da sessão (phase 9, A4): o teto é `limits.ffmpeg_per_session`; aqui fica o que a
            # revisão faz quando elas acabam. Valores de `ui/review.py` e `ui/playback.py`.
            "slots": {
                "per_session": MAX_PROCESSES_PER_SESSION,
                "background_without_slot": "waits_in_queue_without_error",
                "background_preempted_by_cursor": "returns_to_queue",
                "background_yields_to_cursor": True,
                "abandoned_request": "releases_slot",
                "cursor_without_slot_wait_s": FOREGROUND_SLOT_WAIT_S,
            },
            # Pré-carga do episódio (phase 9, passo 5, A2, A3 e A18): valores das constantes de `ui/limits.py`.
            "preload": {
                "scope": "whole_episode",
                "driver": "server_thread_per_workdir",
                "requires_open_page": True,
                "paused_without_page": True,
                "never_delays_play": True,
                "order": ["cursor", "following", "previous_near", "rest"],
                "following_windows": PRELOAD_AHEAD_WINDOWS,
                "previous_windows": PRELOAD_BEHIND_WINDOWS,
                "rest_order": "after_cursor_first_then_before_nearest_first",
                "cursor_source": ["status_query", "cursor_window_request"],
                "on_cursor_move": "reorders_without_redoing_ready_windows",
                "far_job_when_slots_full": "cancelled_and_requeued",
                "slots": {
                    "kind": "secondary_only",
                    "background_slots": PRELOAD_BACKGROUND_SLOTS,
                    "reserved_for_cursor": MAX_PROCESSES_PER_SESSION - PRELOAD_BACKGROUND_SLOTS,
                    "first_background_slot": "window",
                    "second_background_slot": "continuous_audio",
                },
                "proxy_order": "first_use_from_cursor",
                "process_priority": {
                    "platform": "windows",
                    "background": "below_normal",
                    "cursor": "normal",
                    "job_adopted_by_cursor": "normal",
                },
                "tick_s": PRELOAD_TICK_S,
                "idle_tick_s": PRELOAD_IDLE_TICK_S,
                "failed_window_retry_s": PRELOAD_RETRY_S,
                "status": {
                    "route": "/api/review/status",
                    "method": "GET",
                    "query": ["lease", "frame"],
                    # `measuring` (phase 15) e `measuring_progress` (S4, 2.22.0: 0 a 1 enquanto mede, nulo fora disso);
                    # `gain_provisional` e `audio_gain_db` (UI-04, 2.23.0: o áudio já sai com a estimativa e o ganho que leva).
                    "returns": ["resolution", "total", "ready", "ranges", "preparing", "measuring", "measuring_progress",
                                "gain_provisional", "audio_gain_db"],
                    "ranges": "frames_first_inclusive_end_exclusive",
                    "browser_polls": "while_preparing_and_on_every_seek",
                    "creates_derivatives": False,
                    "checks": ["session_cookie", "host", "origin_if_present", "route_method_query_allowlist", "own_lease",
                               "current_version"],
                },
            },
            # Entrega da janela (phase 9, passo 4, A19): a do cursor sai enquanto o FFmpeg codifica, as demais inteiras.
            "delivery": {
                "cursor_window": "progressive_chunked",
                "cursor_window_requires": "http_1_1",
                "headers_after": "initialization_and_first_fragment",
                "codec_source": "initialization_segment",
                "publication": "after_validation",
                "failure_after_first_fragment": "response_interrupted_without_terminator",
                "browser_on_interruption": "discards_partial_and_requests_again",
                "ahead_window": "complete_with_content_length",
                "cached_window": "complete_with_content_length",
                "http_1_0": "complete_with_content_length",
            },
            # GPU da revisão (phase 9, passo 4, A21): sem opção no produto; uma detecção por servidor e retorno à CPU sem erro.
            "gpu": {
                "detection": "once_per_server",
                "after_failure_pause_s": GPU_COOLDOWN_S,
                "window_decode": {
                    "decoder": "nvdec",
                    "when": "provably_equal_to_cpu",
                    "hevc_10_bit": "fractions_only",
                    "h264_10_bit": "cpu",
                    "fallback": "cpu",
                },
                "automatic_proxy": {
                    "pipeline": "nvdec_scale_cuda_nvenc",
                    "encoder": PROXY_GPU_ENCODER,
                    "preset": PROXY_GPU_PRESET,
                    "cq": PROXY_GPU_CQ,
                    "fallback": "libx264",
                    "parallel": {"gpu": AUTO_PROXY_PARALLEL_GPU, "cpu": AUTO_PROXY_PARALLEL_CPU},
                    # MEDIA-02 (2.24.0): fonte com alfa ganha proxy ProRes 4444 com alfa, só pela CPU.
                    "alpha": {"encoder": PROXY_ALPHA_ENCODER, "profile": PROXY_ALPHA_PROFILE,
                              "pixel_format": PROXY_ALPHA_PIXEL_FORMAT, "decode": "cpu"},
                },
                "legacy_stream_and_frame": "cpu",
                "proxy_build_command": "cpu",
            },
        },
        # Stream e scrub são o contrato legado também usado no modo Fonte.
        "stream": {
            "graph": "same_as_full",
            "start": "any_time",
            "container": "mp4_fragmented",
            "movflags": LIVE_MOVFLAGS,
            "video": {
                "encoder": LIVE_VIDEO_ENCODER,
                "preset": LIVE_VIDEO_PRESET,
                "tune": LIVE_VIDEO_TUNE,
                "crf": LIVE_VIDEO_CRF,
                "keyframe_interval_s": LIVE_KEYFRAME_INTERVAL_S,
            },
            "audio": {"codec": "aac", "bitrate": LIVE_AUDIO_BITRATE},
            "first_byte_timeout_s": STREAM_FIRST_BYTE_TIMEOUT_S,
            "stall_timeout_s": STREAM_STALL_TIMEOUT_S,
        },
        "scrub": {"format": "jpeg", "quality": SCRUB_JPEG_QUALITY, "timeout_s": SCRUB_TIMEOUT_S},
        "plan_selection": _ui_plan_selection_capabilities(),
        "source_mode": {
            "kinds": list(SOURCE_VIEW_KINDS),
            "max_side_full_px": SOURCE_MAX_SIDE,
            "canvas": "source",
        },
        "limits": {
            "sessions": SESSION_LIMIT,
            "session_active_s": SESSION_ACTIVE_S,
            "ffmpeg_per_session": MAX_PROCESSES_PER_SESSION,
            "ffmpeg_kinds": list(PROCESS_KINDS),
            "review_ffmpeg_kinds": ["review-video-*", "review-audio-*", "review-proxy-*"],
            "idle_timeout_s": IDLE_TIMEOUT_S,
            "query_max_bytes": QUERY_MAX_BYTES,
            "body_max_bytes": BODY_MAX_BYTES,
        },
        "security": {
            "token_bytes": TOKEN_BYTES,
            "cookie_prefix": COOKIE_PREFIX,
            "cookie_attributes": ["HttpOnly", "SameSite=Strict", "Path=/"],
            "content_security_policy": CONTENT_SECURITY_POLICY,
            "referrer_policy": REFERRER_POLICY,
            "origin_required_on_post": True,
            "errors": [
                "UI_TOKEN_INVALID",
                "UI_HOST_INVALID",
                "UI_ORIGIN_INVALID",
                "UI_SESSION_LIMIT",
                "PLAYBACK_FAILED",
                "FRAME_FAILED",
                "PLAN_NAME_INVALID",
                "PLAN_NOT_FOUND",
            ],
        },
        "approval": {"button": True, "operation": "approve", "popup": True, "per_plan": True},
        "limitations": [
            "o stream legado do modo Fonte não aceita Range",
            "ponytail: com limiter ligado o áudio começa frio na origem de cada reprodução ou busca fora do buffer e as primeiras centenas de amostras diferem da full (a normalização é um ganho estático igual ao da full), pré-aquecer o filtro se o operador revisar planos com limiter",
            "ponytail: o HEVC de 10 bits em `full` lê pela CPU porque a conversão p010le para yuv420p do NVDEC difere no plano V sem escala, e todo H.264 de 10 bits lê pela CPU por falta de prova de igualdade; inserir format=yuv420p10le depois do decode no grafo e provar a igualdade se esses casos precisarem de GPU",
            "ponytail: a trava de ciclo de vida (`ui start` e `ui clean`) não cobre servidor iniciado direto por `python -m editor.ui.server` e um pid reaproveitado por outro programa a faz parecer ocupada até ele terminar, registrar também a hora de criação do dono se isso ocorrer de verdade",
            "ponytail: a impressão das fontes usa tamanho e mtime_ns e não detecta troca que preserve os dois, usar hash parcial do conteúdo se esse caso aparecer",
        ],
    }


def collect_capabilities(model_dir: Path | None = None) -> dict[str, Any]:
    """Coleta capacidades locais sem editar arquivos, baixar componentes ou acessar a rede."""

    system = dependencies.detect_system()
    ffmpeg = dependencies.detect_ffmpeg()
    whisper = dependencies.detect_whisper_backend()
    gpu = dependencies.detect_gpu()
    cuda_runtime = (
        dependencies.detect_cuda_runtime()
        if gpu["status"] == "available"
        else {
            "status": gpu["status"],
            "device_count": 0,
            "reason": "GPU NVIDIA não está disponível para sondar o runtime CUDA",
        }
    )
    cuda = _cuda_dependency(gpu, whisper, cuda_runtime)
    # Sonda Metal best effort; ausência nunca falha a jornada e nunca muda a recomendação nesta fatia.
    metal = dependencies.detect_metal()
    models = dependencies.discover_models(model_dir or default_model_root())
    recommendation = choose_recommendation(models, cuda["status"])

    # O inventário precisa refletir o contrato v2 e os comandos reais, mas sem
    # declarar como disponíveis operações que dependem de componentes ausentes.
    ffprobe_status = ffmpeg["tools"]["ffprobe"]["status"]
    render_status = _combine_statuses(ffmpeg["status"], ffmpeg["encoders"]["status"], ffmpeg["filters"]["status"])
    render_requires = ["ffmpeg", "ffprobe", *dependencies.RENDER_ENCODERS, *dependencies.RENDER_FILTERS]
    max_cut_boundaries = max(0, MAX_SEGMENTS - 1)

    # `proxy build` só codifica vídeo (o áudio é copiado), então exige libx264 e não o AAC dos renders.
    proxy_build_status = (
        ffmpeg["status"]
        if ffmpeg["status"] != "available"
        else "available"
        if PROXY_VIDEO_ENCODER in ffmpeg["encoders"]["available"]
        else "unsupported"
    )

    transcribe_status = _combine_statuses(whisper["status"], models["status"])
    operations = {
        "capabilities": _operation("available", [], "consulta local sem efeitos colaterais"),
        "init": _operation(
            "available",
            [],
            "prepara a estrutura técnica do trabalho sem criar estado editorial",
        ),
        # Suggest lê o artefato já publicado; disponibilidade não depende de Whisper ou FFmpeg.
        "captions_suggest": {
            **_operation("available", ["analysis/transcription/<source-id>.json"], "frases originais somente leitura; tradução feita pelo agente"),
            "command": "captions suggest",
            "required": ["workdir", "source_id"],
            "optional": ["start_s", "end_s", "max_chars", "max_duration_s"],
            "max_chars": {
                "default": caption_suggestions.SUGGEST_MAX_CHARS_DEFAULT,
                "min": caption_suggestions.SUGGEST_MAX_CHARS_MIN,
                "max": caption_suggestions.SUGGEST_MAX_CHARS_MAX,
            },
            "max_duration_s": {
                "default": caption_suggestions.SUGGEST_MAX_DURATION_DEFAULT_S,
                "min": caption_suggestions.SUGGEST_MAX_DURATION_MIN_S,
                "max": caption_suggestions.SUGGEST_MAX_DURATION_MAX_S,
            },
            "pause_break_s": caption_suggestions.SUGGEST_PAUSE_BREAK_S,
            "sentence_end_chars": list(caption_suggestions.SUGGEST_SENTENCE_END_CHARS),
            "max_transcription_bytes": MAX_TRANSCRIPTION_BYTES,
            "closes_on_segment_change": True,
            "window": "start_s <= word.start_s < end_s; última palavra pode terminar depois de end_s",
            "output_fields": ["source_id", "language", "source_sha256", "chunks"],
            "chunk_fields": ["in_s", "out_s", "text", "words", "min_probability"],
            "writes_files": False,
            "translates": False,
            "limitations": [
                "palavra indivisível pode ultrapassar sozinha max_chars e max_duration_s",
                "ponytail: uma transcrição por fonte; preservar análises antes de transcrever outro idioma, ampliar quando houver demanda real",
            ],
        },
        # Cuts suggest lê a transcrição publicada e inspeciona a fonte por FFprobe (taxa de quadros e prova de que
        # a transcrição é da fonte atual); sem FFprobe o comando recusa com DEPENDENCY_MISSING.
        "cuts_suggest": {
            **_operation(
                ffprobe_status,
                ["analysis/transcription/<source-id>.json", "ffprobe"],
                "trechos a manter pela regra de pausas e candidatos a corte somente leitura; vícios e repetições nunca são cortados sozinhos",
            ),
            "command": "cuts suggest",
            "required": ["workdir", "source_id"],
            "optional": ["start_s", "end_s", "min_pause_s", "pad_before_s", "pad_after_s", "max_pause_keep_s", "min_keep_s"],
            **{
                name: {"default": default, "min": bounds[0], "max": bounds[1]}
                for name, default, bounds in (
                    ("min_pause_s", cut_suggestions.CUTS_MIN_PAUSE_DEFAULT_S, cut_suggestions.CUTS_MIN_PAUSE_RANGE_S),
                    ("pad_before_s", cut_suggestions.CUTS_PAD_BEFORE_DEFAULT_S, cut_suggestions.CUTS_PAD_BEFORE_RANGE_S),
                    ("pad_after_s", cut_suggestions.CUTS_PAD_AFTER_DEFAULT_S, cut_suggestions.CUTS_PAD_AFTER_RANGE_S),
                    ("max_pause_keep_s", cut_suggestions.CUTS_MAX_PAUSE_KEEP_DEFAULT_S, cut_suggestions.CUTS_MAX_PAUSE_KEEP_RANGE_S),
                    ("min_keep_s", cut_suggestions.CUTS_MIN_KEEP_DEFAULT_S, cut_suggestions.CUTS_MIN_KEEP_RANGE_S),
                )
            },
            "fillers": {"language": "pt", "words": sorted(cut_suggestions.CUTS_FILLERS_PT)},
            "window": "start_s <= word.start_s < end_s",
            "output_fields": ["source_id", "language", "source_sha256", "fillers_checked", "frame_rate", "keep", "candidates"],
            "candidate_types": ["pause", "filler", "repeat", "short_keep"],
            "stale_error": "ANALYSIS_STALE",
            "writes_files": False,
            "limitations": [
                "só pausas viram keep; vícios, repetições e hesitações são candidatos para o agente decidir",
                "ponytail: confere a fonte por tamanho e duração, sem SHA-256, calcular o hash se uma regravação de mesmo tamanho e duração aparecer",
            ],
        },
        # Porta de entrada permissiva (MEDIA-03): qualquer mídia que o FFmpeg decodifique vira uma fonte do contrato em
        # `sources/derived/`; os valores vêm de `normalize.py`.
        "source_normalize": {
            **_operation(
                ffmpeg["status"],
                ["ffmpeg", "ffprobe", "libx264", "libx265", "prores_ks", "aac"],
                "converte vídeo, áudio ou imagem de qualquer formato decodificável numa fonte aceita pelo plano",
            ),
            "command": "source normalize",
            "required": ["workdir", "input"],
            "optional": ["source_id", "audio_stream"],
            "output": f"{source_normalize.DERIVED_DIRECTORY.as_posix()}/<source-id>.<mp4|mov|wav|png>",
            "recipe": f"{source_normalize.DERIVED_DIRECTORY.as_posix()}/<source-id>{source_normalize.RECIPE_SUFFIX}",
            "video": {"8_bit": "h264 crf 12 yuv420p", "10_bit": "hevc main10 crf 12 yuv420p10le",
                      "alpha": "prores 4444 yuva444p10le .mov"},
            "audio": {"with_video": f"aac {source_normalize.AUDIO_BITRATE} 48 kHz", "audio_only": "wav pcm_s16le 48 kHz"},
            "image": "png rgb24 or rgba",
            "applies": ["display rotation", "constant frame rate", "square pixels", "tv range", "color tags kept"],
            "refused_demuxers": sorted(source_normalize.REFUSED_DEMUXERS),
            "protocols": [source_normalize.PROTOCOL_WHITELIST],
            "original_untouched": True,
            "limitations": [
                "ponytail: só CPU (libx264, libx265, prores_ks); usar NVENC quando normalizar fonte longa em 4K pesar no fluxo",
                "HDR continua HDR: o tone mapping é do render (profile.hdr_tonemap)",
            ],
        },
        # Filtro FFmpeg livre do plano (PLAN-03): os quatro campos, a regra fechada e as invariantes, de `plan/filters.py`.
        "plan_filter": {
            **_operation("available", [], "cadeia linear de filtros FFmpeg em quatro pontos do plano, igual na full, na preview e na revisão"),
            "fields": ["segments[].video.filter", "segments[].audio.filter", "profile.filter", "audio_processing.filter"],
            "max_chars": plan_filters.FILTER_MAX_CHARS,
            "classified_ffmpeg_version": plan_filters.FFMPEG_CLASSIFIED_VERSION,
            "video_filters": sorted(plan_filters.VIDEO_FILTERS),
            "audio_filters": sorted(plan_filters.AUDIO_FILTERS),
            "refused": {
                "io": sorted(plan_filters.IO_FILTERS),
                "timing": sorted(plan_filters.TIMING_FILTERS),
                "hardware": sorted(plan_filters.HARDWARE_FILTERS),
                "characters": sorted(plan_filters.FILTER_FORBIDDEN_CHARACTERS),
                "option_keys_containing": plan_filters.FILE_KEY_MARKER,
                "positional_in": sorted(plan_filters.FILE_OPTIONS),
            },
            "invariants": {
                "video": "scale cover to canvas, setsar=1, format=yuv420p",
                "audio": "aresample 48 kHz, stereo",
            },
            "order": {
                "segments[].video.filter": "end of the segment branch, before concat",
                "segments[].audio.filter": "after the group tracks are summed, before the crossfade fades",
                "profile.filter": "after letterbox, grain and vignette, below layers and captions",
                "audio_processing.filter": "on the global mix, before normalization and limiter",
            },
            "errors": ["PLAN_INVALID"],
            "limitations": [
                "ponytail: valores em pixel não são escalados na preview nem nas frações",
                "ponytail: expressões de tempo ou de quadro e filtros com estado recomeçam no instante T da revisão; a full é a referência",
            ],
        },
        "analyze_transcribe": _operation(
            transcribe_status,
            ["faster-whisper", "ctranslate2", "modelo local"],
            "backend e modelo Whisper local são necessários",
        ),
        "analyze_audio": _operation(
            ffmpeg["status"],
            ["ffmpeg", "ffprobe"],
            "FFmpeg e FFprobe são necessários para analisar áudio",
        ),
        # Duas origens (2.15.0): `--input` (arquivo) ou `--timeline` (a montagem do plano, no lugar da preview na auditoria).
        "extract_frames": {
            **_operation(
                ffmpeg["status"],
                ["ffmpeg", "ffprobe"],
                "FFmpeg e FFprobe são necessários para extrair frames",
            ),
            "origins": ["input", "timeline"],
            "timeline": {
                "flag": "--timeline",
                "plan_flag": "--plan",
                "canvas": "full",
                "reads": "originais",
                "default_source_id": ["timeline", "timeline-<plano>"],
                "requires_preview": False,
                "requires_approval": False,
            },
        },
        "plan_validate": _operation(
            ffprobe_status,
            ["ffprobe"],
            "validação local de plan.json e das fontes declaradas",
        ),
        # Exportação opcional: a revisão acontece na interface e a preview não afeta a aprovação.
        "render_preview": {
            **_operation(
                render_status,
                render_requires,
                "exportação opcional da preview linear com publicação atômica, sem efeito na aprovação",
            ),
            "optional": True,
            "affects_approval": False,
        },
        # Aprovação v2 (phase 7): vincula plano e fontes, sem preview, pela CLI ou pelo botão da interface.
        "approve": _approval_capabilities(ffprobe_status),
        "render_full": _operation(
            render_status,
            render_requires,
            "renderização final condicionada à aprovação v2 vigente (plano e fontes), sem olhar a preview",
        ),
        # Exportação das legendas do plano aprovado (phase 20): só texto, sem FFmpeg; a validação lê as fontes por FFprobe.
        "render_captions": {
            **_operation(
                ffprobe_status,
                ["ffprobe"],
                "exporta as legendas posicionadas do plano aprovado em SRT ou VTT, sem renderizar mídia",
            ),
            "command": "render captions",
            "required": ["format"],
            "optional": ["workdir", "plan"],
            "formats": list(SUBTITLE_FORMATS),
            "files": {fmt: f"captions.{fmt}" for fmt in SUBTITLE_FORMATS},
            "destination": "plan_directory",
            "approval_barrier": {
                "same_as": "render_full",
                "required": "APPROVAL_REQUIRED",
                "stale": "APPROVAL_STALE",
            },
            "no_captions_error": "CAPTIONS_REQUIRED",
            "errors": [
                "ARGUMENT_INVALID",
                "PLAN_INVALID",
                "APPROVAL_REQUIRED",
                "APPROVAL_STALE",
                "CAPTIONS_REQUIRED",
                "OUTPUT_INVALID",
                "OUTPUT_PUBLISH_FAILED",
            ],
            "envelope_fields": [
                "artifact_path",
                "relative_artifact_path",
                "format",
                "cue_count",
                "plan_sha256",
                "warnings",
            ],
            "warnings": {"CAPTIONS_UNPLACED": "itens sem ocorrência na timeline ficam fora do arquivo"},
            "publication": "atomic_replace",
            "touches_approval": False,
            "renders_media": False,
            "cue_per": "occurrence",
            "time_source": "plan_validate.captions.occurrences",
            "time_rounding": "milliseconds_half_up",
            "encoding": "utf-8-no-bom-lf",
            "vtt_escapes": ["&", "<", ">"],
            "limitations": [
                "só as quebras de linha explícitas do texto entram; a quebra automática do grafo não",
                "o VTT sai sem posição nem estilo",
            ],
        },
        "ui": _ui_capabilities(render_status, render_requires),
        "proxy_build": _operation(
            proxy_build_status,
            ["ffmpeg", "ffprobe", PROXY_VIDEO_ENCODER],
            "cria ou reutiliza proxies leves das fontes de vídeo grandes, só por comando explícito",
        ),
    }

    return {
        "cli_version": CLI_VERSION,
        "system": {
            **system,
            "gpu": gpu,
        },
        "dependencies": {
            "ffmpeg": ffmpeg,
            "whisper": whisper,
            "cuda": cuda,
        },
        "models": models,
        "devices": {
            "auto": {
                "status": "available",
                "resolves_to": recommendation["device"],
                "reason": "seleção automática usa a recomendação local",
            },
            "cpu": {
                "status": "available",
                "recommended": recommendation["device"] == "cpu",
                "reason": "CPU é o baseline obrigatório do MVP",
            },
            "cuda": {
                "status": cuda["status"],
                "recommended": recommendation["device"] == "cuda",
                "gpu_count": len(gpu["devices"]),
                "reason": cuda["reason"],
            },
            # Metal é só reporte nesta fatia; o compute garantido permanece CPU int8 (ou CUDA quando recomendado).
            "metal": {
                "status": metal["status"],
                "recommended": False,
                "reason": metal["reason"],
            },
        },
        # Contêineres e codecs aceitos nas fontes, lidos das constantes de `media.py` que a validação
        # usa (fonte única). Fontes audiovisuais: `.mp4` e `.mov`, vídeo H.264 ou HEVC (Main e Main 10,
        # `yuv420p`, `yuv420p10le` ou `yuvj420p`, este de faixa cheia) com um stream de vídeo real e no máximo um de áudio AAC. Trilhas
        # de dados (`tmcd`) e miniatura anexada são ignoradas; toda saída é `yuv420p` de 8 bits.
        "formats": {
            "status": "available",
            "video": [suffix.removeprefix(".") for suffix in VIDEO_SOURCE_EXTENSIONS],
            "audio": sorted(suffix.removeprefix(".") for suffix in PLAN_AUDIO_SOURCE_EXTENSIONS),
            "image": [suffix.removeprefix(".") for suffix in IMAGE_FORMATS],
            "codecs": {
                "video": list(SOURCE_VIDEO_CODECS),
                "audio": sorted({codec for codecs in SOURCE_AUDIO_CODECS.values() for codec in codecs}),
                "image": ["png", "mjpeg", "webp"],
            },
            "hevc": {
                "profiles": list(HEVC_PROFILES),
                "pixel_formats": list(HEVC_PIXEL_FORMATS),
            },
            # MEDIA-02: vídeo com transparência, só em fonte usada por camada `type: "video"`.
            "alpha_layer": {
                "containers": [suffix.removeprefix(".") for suffix in ALPHA_LAYER_EXTENSIONS],
                "codecs": list(ALPHA_LAYER_VIDEO_CODECS),
                "profiles": list(ALPHA_LAYER_PRORES_PROFILES),
                "pixel_formats": list(ALPHA_LAYER_PIXEL_FORMATS),
                "usage": "layer_video_only",
            },
            "output_pixel_format": OUTPUT_PIXEL_FORMAT,
            "ignored_streams": {
                "codec_types": list(IGNORED_STREAM_CODEC_TYPES),
                "dispositions": list(IGNORED_STREAM_DISPOSITIONS),
            },
        },
        "source_id": _source_id_capabilities(),
        "plan_selection": _plan_selection_capabilities(),
        "plan": {
            "schema_version": PLAN_SCHEMA_VERSION,
            # Fonte única das allowlists e limites; estilo reutiliza layers.text_style abaixo.
            "captions": {
                "optional": True,
                "fields": sorted(caption_schema.CAPTIONS_FIELDS),
                "required": sorted(caption_schema.CAPTIONS_FIELDS),
                "item_fields": sorted(caption_schema.CAPTION_ITEM_FIELDS),
                "item_required": sorted(caption_schema.CAPTION_ITEM_FIELDS),
                "style_fields": sorted(caption_schema.CAPTION_STYLE_FIELDS),
                "style_required": ["font", "size_px", "color"],
                "align_default": caption_schema.DEFAULT_CAPTION_ALIGN,
                "default_boxes": {ratio: dict(box) for ratio, box in caption_schema.DEFAULT_CAPTION_BOXES.items()},
                "min_items": caption_schema.MIN_CAPTION_ITEMS,
                "max_items": caption_schema.MAX_CAPTION_ITEMS,
                "max_text_chars": caption_schema.MAX_CAPTION_TEXT_CHARS,
                "max_duration_s": caption_schema.MAX_CAPTION_DURATION_SECONDS,
                "min_occurrence_s": caption_schema.MIN_CAPTION_OCCURRENCE_SECONDS,
                "overlap_tolerance_s": caption_schema.CAPTION_OVERLAP_TOLERANCE_SECONDS,
                "time_reference": "source",
                "style_reference": "plan.layers.text_style",
                "wrap": True,
                "anchor": "box_bottom",
                "draw_order": "above_layers",
                "mapping": {
                    "reference": "audio_tracks",
                    "cut_windows": ["audio_start_s", "audio_end_s"],
                    "loop_tracks": "ignored",
                    "repeated_source": "all_occurrences",
                    "contiguous_same_item": "merged",
                    "overlapping_items": "PLAN_INVALID",
                    "envelope_fields": ["items", "occurrences", "unplaced"],
                    "item_base": 1,
                    "unplaced": "items sem ocorrência após cortes e descarte de fragmentos curtos",
                },
                "limitations": ["sem estilo por item, animação ou karaokê", "quebra de linha aproximada; conferir os quadros da preview"],
            },
            "source_kinds": sorted(SOURCE_KINDS),
            "profile": {
                # Mantido por compatibilidade: é a proporção horizontal, a única com `max_full_width`.
                # A allowlist completa de `profile.aspect_ratio` é `aspect_ratios`; um plano usa uma só.
                "aspect_ratio": LANDSCAPE_ASPECT_RATIO,
                "aspect_ratios": list(ASPECT_RATIOS),
                "max_full_width_applies_to": [LANDSCAPE_ASPECT_RATIO],
                "canvas": _canvas_capabilities(),
                "max_full_width_default": DEFAULT_MAX_FULL_WIDTH,
                "max_full_width_min": MIN_MAX_FULL_WIDTH,
                "max_full_width_max": MAX_MAX_FULL_WIDTH,
                "max_full_width_step": MAX_FULL_WIDTH_STEP,
                # Campos de `data.profile` em `plan validate` e nos renders; os da segunda lista só
                # existem no 16:9. `upscale` avisa, não bloqueia: lista os segmentos cuja fonte original
                # é ampliada no canvas da full, `segment` com base 1 (o `index` da timeline) e `factor`
                # com 2 casas, só acima de 1.0. O fator é, no `crop`, a largura do canvas sobre a do
                # recorte do maior `zoom` do `reframe` (ou o central) e, no `contain`/`preserve`, a
                # escala da imagem inteira; em qualquer `fit` o `motion` o multiplica pelo maior `zoom`
                # entre `from` e `to`. Lista vazia significa que nenhum segmento é ampliado.
                "envelope_fields": ["aspect_ratio", "full_width", "full_height", "upscale"],
                "envelope_fields_landscape_only": ["max_full_width", "effective_full_width"],
                "upscale": {
                    "envelope": "profile.upscale",
                    "item_fields": ["segment", "factor"],
                    "segment_base": 1,
                    "factor_decimals": 2,
                    "factor_greater_than": 1.0,
                    "blocks_render": False,
                },
                # Acabamento global (phase 13): opcional, ausente = saída da 2.4.0. Entra no grafo depois da
                # montagem e antes das camadas e legendas, então texto e logo ficam sem grão nem vinheta e a
                # faixa fica por baixo deles. Valores e faixas lidos de `plan/schema.py`.
                "letterbox": {
                    "field": "profile.letterbox",
                    "values": [LETTERBOX_ASPECT_RATIO],
                    "applies_to": [LANDSCAPE_ASPECT_RATIO],
                    "band_fraction": round(LETTERBOX_BAND_FRACTION, 4),
                    "bands": "top_and_bottom_black",
                    "caption_default_box": "visible_area",
                    "under": ["layers", "captions"],
                    "warning": {
                        "envelope": "profile.letterbox_warnings",
                        "present": "only_when_a_box_crosses_a_band_edge",
                        "item_fields": ["kind", "layer", "edges"],
                        "kinds": ["layer", "captions"],
                        "layer_base": 1,
                        "edges": ["top", "bottom"],
                        "blocks_render": False,
                    },
                },
                "grain": {
                    "field": "profile.grain",
                    "type": "integer",
                    "min": GRAIN_MIN,
                    "max": GRAIN_MAX,
                    "mode": "static",
                    "seed": GRAIN_SEED,
                },
                "vignette": {
                    "field": "profile.vignette",
                    "type": "number",
                    "min": VIGNETTE_MIN,
                    "max": VIGNETTE_MAX,
                    "zero": "no_effect",
                    "max_angle_rad": round(VIGNETTE_MAX_ANGLE_RAD, 6),
                },
            },
            "motion": {
                "status": "available",
                "interpolation": "linear",
                "zoom_min": MOTION_ZOOM_MIN,
                "zoom_max": MOTION_ZOOM_MAX,
            },
            # Reenquadramento (phase 5): foco estático (1 keyframe) ou deslizante entre pontos marcados
            # no tempo, sobre a fonte original. Limites e padrões lidos de `plan/schema.py`; `t_s` é
            # relativo ao início do segmento, `x`/`y` são normalizados sobre a fonte e o recorte é
            # encostado na borda (nunca mostra preto). Só com `fit: crop` e nunca junto de `motion`.
            "reframe": {
                "status": "available",
                "field": "segments[].video.reframe",
                "keyframe_fields": sorted(KEYFRAME_FIELDS),
                "max_keyframes": MAX_REFRAME_KEYFRAMES,
                "zoom_min": REFRAME_ZOOM_MIN,
                "zoom_max": REFRAME_ZOOM_MAX,
                "zoom_default": DEFAULT_REFRAME_ZOOM,
                "interpolations": list(REFRAME_INTERPOLATIONS),
                "interpolation_default": DEFAULT_REFRAME_INTERPOLATION,
                "requires_fit": "crop",
                "excludes": ["motion"],
                "time_reference": "segment_start",
                "coordinates": "normalized_source",
                "edge": "clamp",
            },
            # Cor (phase 21): `sources[].input_lut` (LUT de conversão da fonte, em segmento e em camada de vídeo) e
            # `segments[].video.look` (LUT criativa com `intensity`, mistura antes e depois da LUT). Campos, extensão, limites do
            # `.cube`, faixa e padrão da intensidade lidos de `plan/schema.py`; a ordem é faixa ou LUT de conversão, look, volta
            # a YUV. Fonte em faixa cheia (`yuvj420p` ou `color_range` pc) é convertida para a faixa de TV, e a saída marca
            # BT.709/tv só com cor ativa; plano sem cor tem o grafo da 2.13.0. HDR sem `input_lut` recebe tone mapping (2.17.0).
            "color": {
                "status": "available",
                "input_lut": {"field": "sources[].input_lut", "applies_to": "kind video", "scope": ["segments", "layers.video"]},
                "look": {
                    "field": "segments[].video.look",
                    "fields": sorted(caption_schema.LOOK_FIELDS),
                    "defaults": dict(sorted(caption_schema.LOOK_DEFAULTS.items())),
                    "ranges": {name: list(bounds) for name, bounds in sorted(caption_schema.LOOK_RANGES.items())},
                },
                "cube": {
                    "extension": caption_schema.CUBE_EXTENSION,
                    "max_bytes": caption_schema.CUBE_MAX_BYTES,
                    "lut_3d_size": list(caption_schema.CUBE_SIZE_RANGE),
                    "lut_1d": "refused",
                    "path": "same rule as sources (relative confined to the workdir, absolute only a regular file, no links)",
                },
                "order": ["range_or_input_lut", "look", "yuv420p"],
                "full_range": {"accepted": True, "hevc_pixel_formats": list(HEVC_PIXEL_FORMATS), "output_range": "tv"},
                "output_marking": {"when": "color_active", "value": "bt709/tv"},
                "approval": "binds the content of each .cube and typographic font (approve.binding)",
                "source_record_fields": ["color_space", "color_transfer", "color_primaries", "color_range", "hdr", "dolby_vision"],
                "hdr_tonemap": {
                    "field": "profile.hdr_tonemap",
                    "default": caption_schema.HDR_TONEMAP_DEFAULT,
                    "operator": caption_schema.HDR_TONEMAP_OPERATOR,
                    "reference_nits": caption_schema.HDR_TONEMAP_REFERENCE_NITS,
                    "skipped_when": "source has input_lut",
                    "record_field": "sources[].tonemap",
                },
                "warnings": {
                    HDR_NOT_TONEMAPPED: "fonte HDR sem tone mapping (hdr_tonemap false ou input_lut) é convertida para SDR de 8 bits direto",
                    SOURCE_VFR: "fonte com taxa de quadros provavelmente variável (r_frame_rate diferente de avg_frame_rate); converta com source normalize",
                },
                "warnings_in": ["plan validate", "render preview", "render full"],
                "errors": ["PLAN_INVALID"],
            },
            # Trilhas de áudio com posição própria (phase 17): lista de topo opcional, fora dos segmentos. Campos, roles,
            # tetos e faixa de ganho lidos de `plan/schema.py`. `start_s` e `end_s` são da timeline; `in_s`, os fades e o
            # `t_s` dos pontos contam do início da trilha (fonte e trilha, respectivamente); fades e pontos são lineares
            # (os pontos em dB) e somam ao `gain_db`. O `role` é o barramento do ducking (`plan.audio_processing.ducking`): só `music` é reduzida.
            "audio_tracks": {
                "status": "available",
                "field": "audio_tracks",
                "item_fields": sorted(AUDIO_TRACK_FIELDS),
                "required_fields": ["end_s", "role", "source_id", "start_s"],
                "roles": list(AUDIO_TRACK_ROLES),
                "max_tracks": MAX_AUDIO_TRACKS,
                "max_gain_points": MAX_AUDIO_TRACK_GAIN_POINTS,
                "gain_db_min": AUDIO_TRACK_GAIN_MIN_DB,
                "gain_db_max": AUDIO_TRACK_GAIN_MAX_DB,
                "gain_point_fields": sorted(GAIN_POINT_FIELDS),
                "time_reference": {"position": "timeline", "fades_and_gain_points": "track_start"},
                "interpolation": {"fades": "linear", "gain_points": "linear_db"},
                "mix": "sum_before_normalization_and_limiter",
            },
            # Ducking da música sob a fala (phase 19, `audio_processing.ducking`): `false` ou ausente não muda nada (plano, hash e
            # grafo da 2.11.0); o objeto (inclusive `{}`) liga e os campos ausentes valem `defaults`. Faixas, padrões e o teto
            # de trechos de fala lidos de `plan/schema.py`, `plan/validation.py` e `analysis/audio.py`.
            "audio_processing": {
                "ducking": {
                    "status": "available",
                    "field": "audio_processing.ducking",
                    "accepts": ["false", "object"],
                    "fields": sorted(DUCKING_FIELDS),
                    "ranges": {name: list(bounds) for name, bounds in sorted(DUCKING_RANGES.items())},
                    "defaults": dict(sorted(DUCKING_DEFAULTS.items())),
                    "units": {"reduction_db": "dB", "attack_s": "s", "release_s": "s"},
                    "voice": ["segments[].audio (keep, replace, mix)", "audio_tracks[].role=voice"],
                    "reduced": ["audio_tracks[].role=music"],
                    "not_reduced": ["audio_tracks[].role=effect", "voice"],
                    "speech": {
                        "source": "analysis/audio/<source_id>.json",
                        "definition": "complement_of_silence",
                        "silence_threshold_dbfs": SILENCE_THRESHOLD_DBFS,
                        "silence_min_duration_s": SILENCE_MIN_DURATION_SECONDS,
                        "max_fragments": MAX_DUCKING_SPEECH_RUNS,
                    },
                    "requires_analysis": "analyze audio de cada fonte de voz antes de render preview, render full e da revisão",
                    "errors": ["ANALYSIS_REQUIRED", "ANALYSIS_STALE", "ANALYSIS_INVALID", "PLAN_INVALID"],
                    "curve": "linear_db_ramps",
                    "mix": "before_global_amix_then_normalization_and_limiter",
                    "validate_reads_analysis": False,
                },
            },
            "cuts": {
                "types": sorted(CUT_TYPES),
                "max_boundaries": max_cut_boundaries,
                "max_duration_seconds": MAX_CUT_DURATION_SECONDS,
                # Crossfade nos cortes J e L (phase 18): campo booleano opcional, padrão `false` (sem ele o áudio, o
                # hash e o grafo são os da 2.9.0). A duração é a do corte; a curva é equal-power (`afade curve=qsin`
                # nos dois lados), que mantém o nível na sobreposição de fontes não correlacionadas.
                "crossfade": {
                    "status": "available",
                    "field": "cuts[].crossfade",
                    "type": "boolean",
                    "default": False,
                    "applies_to": sorted(CUT_TYPES),
                    "duration": "cut_duration_s",
                    "curve": "equal_power",
                },
            },
            "layers": {
                "types": sorted(LAYER_TYPES),
                "fit_modes": sorted(LAYER_FIT_MODES),
                "max_count": MAX_LAYERS,
                # Estilo da camada de texto (phase 5): `layers[].shadow` e `layers[].outline`, só em
                # `type: "text"`. Faixas, campos e padrões lidos de `plan/schema.py`; os valores em
                # pixels são da largura da full e a preview os escala como o `size_px`. Sombra e
                # contorno são recortados pela caixa da camada; a caixa de fundo (`box`, phase 20) tem
                # a própria folga, que mantém o texto dentro da superfície.
                "text_style": {
                    "status": "available",
                    "applies_to": ["text"],
                    "pixel_reference": "full_width",
                    "preview_scaling": "proportional_to_width",
                    "clipped_by": "layer_box",
                    "shadow": {
                        "field": "layers[].shadow",
                        "fields": sorted(SHADOW_FIELDS),
                        "required": sorted(SHADOW_REQUIRED_FIELDS),
                        "offset_px_min": SHADOW_OFFSET_MIN,
                        "offset_px_max": SHADOW_OFFSET_MAX,
                        "blur_px_min": SHADOW_BLUR_MIN,
                        "blur_px_max": SHADOW_BLUR_MAX,
                        "color_default": DEFAULT_SHADOW_COLOR,
                        "opacity_min": SHADOW_OPACITY_MIN,
                        "opacity_max": SHADOW_OPACITY_MAX,
                        "opacity_default": DEFAULT_SHADOW_OPACITY,
                    },
                    "outline": {
                        "field": "layers[].outline",
                        "fields": sorted(OUTLINE_FIELDS),
                        "required": sorted(OUTLINE_REQUIRED_FIELDS),
                        "width_px_min": OUTLINE_WIDTH_MIN,
                        "width_px_max": OUTLINE_WIDTH_MAX,
                        "color_default": DEFAULT_OUTLINE_COLOR,
                    },
                    # Caixa de fundo (phase 20): campos, faixas e padrões lidos de `plan/schema.py`. Vale na camada
                    # `text` e em `captions.style`; uma caixa por bloco (largura da linha mais longa) ou, com
                    # `mode: "line"` (2.17.0), uma por linha, com o texto deslocado pela folga e a quebra descontando as
                    # duas folgas.
                    "box": {
                        "applies_to": ["layers[].box", "captions.style.box"],
                        "fields": sorted(BOX_FIELDS),
                        "required": [],
                        "color_default": DEFAULT_BOX_COLOR,
                        "opacity_min": BOX_OPACITY_MIN,
                        "opacity_max": BOX_OPACITY_MAX,
                        "opacity_default": DEFAULT_BOX_OPACITY,
                        "padding_px_min": BOX_PADDING_MIN,
                        "padding_px_max": BOX_PADDING_MAX,
                        "padding_px_default": DEFAULT_BOX_PADDING_PX,
                        "padding_px_reference": "full_width",
                        "preview_scaling": "proportional_to_width",
                        "draw_order": ["box", "shadow", "text"],
                        "granularity": "block",
                        "modes": list(BOX_MODES),
                        "mode_default": DEFAULT_BOX_MODE,
                        "wrap_discounts_padding": True,
                        "limitations": ["no modo line as linhas são desenhadas uma a uma, na altura de linha do drawtext; uma linha só fica no bloco"],
                    },
                },
            },
        },
        "render": {
            "status": "available",
            # O grafo nunca volta à linha de comando; o FFmpeg lê o filtro UTF-8 por arquivo.
            # A flag e o teto variam por sistema e são reportados para agentes não chutarem.
            "filter_transport": "file",
            "filter_option": dependencies.ffmpeg_filter_option(),
            "max_command_characters": dependencies.max_command_characters(),
            "preview_max_dimension": MAX_PREVIEW_DIMENSION,
            "full_default_max_width": DEFAULT_MAX_FULL_WIDTH,
            # `size_px` de uma camada de texto vale na largura da full; a preview o escala pela razão
            # das larguras (arredondado, mínimo 1) e a full renderiza o valor declarado.
            "text_size": {"size_px_reference": "full_width", "preview_scaling": "proportional_to_width"},
            # `--accel gpu` é opt-in: "available" significa que o FFmpeg expõe NVENC e decode CUDA;
            # a GPU só é confirmada ao renderizar, e a falha cai para CPU (campo video.accel do envelope).
            "gpu_acceleration": {
                "status": (
                    "available"
                    if ffmpeg["tools"]["ffmpeg"]["status"] == "available"
                    and dependencies.gpu_acceleration_available(Path(ffmpeg["tools"]["ffmpeg"]["path"]))
                    else "unavailable"
                ),
                "flag": "--accel gpu",
                "encoder": dependencies.GPU_VIDEO_ENCODER,
                "decoder": dependencies.GPU_HWACCEL,
                "fallback": "cpu",
            },
            # Preset de qualidade da full (phase 5, decisão 20): `--quality` só existe em `render full`; a
            # preview usa sempre o padrão e a escolha fica fora do plano, da aprovação e de qualquer hash.
            # Presets e parâmetros são as constantes de `render/preview.py` que o encoder também lê;
            # `presets` guarda a ordem crescente de qualidade (o envelope serializa as chaves ordenadas).
            "quality": {
                "status": "available",
                "flag": "--quality",
                "presets": list(QUALITY_CHOICES),
                "default": DEFAULT_QUALITY,
                "applies_to": ["render_full"],
                "preview": DEFAULT_QUALITY,
                "in_approval_hash": False,
                "fallback": "gpu_to_cpu_keeps_preset",
                "parameters": {
                    "cpu": {
                        "encoder": CPU_VIDEO_ENCODER,
                        "preset": CPU_ENCODER_PRESET,
                        "rate_control": "crf",
                        "values": {name: QUALITY_PRESETS[name].crf for name in QUALITY_CHOICES},
                    },
                    "gpu": {
                        "encoder": dependencies.GPU_VIDEO_ENCODER,
                        "preset": GPU_ENCODER_PRESET,
                        "rate_control": "vbr",
                        "quality_parameter": "cq",
                        "values": {name: QUALITY_PRESETS[name].cq for name in QUALITY_CHOICES},
                        "levels": {name: QUALITY_PRESETS[name].nvenc_level for name in QUALITY_CHOICES},
                    },
                },
                "envelope": "video.quality",
            },
            # Decodificação seletiva (phase 4, F1): ligada por padrão e sem flag, pois a saída é
            # provada equivalente. Os tetos vêm do planejador `render/windows.py`; se o render
            # janelado falhar (exceto timeout) ele é repetido uma vez sem janelas. `data.decode`
            # do envelope informa `windowed`, `inputs` e `sources` do grafo publicado.
            "decode_windows": {
                "status": "available",
                "default": "on",
                "applies_to": ["render_preview", "render_full"],
                "source_kinds": ["video"],
                "merge_gap_seconds": MERGE_GAP_S,
                "end_slack_seconds": END_SLACK_S,
                "max_windows_per_source": MAX_WINDOWS_PER_SOURCE,
                "max_video_inputs": MAX_VIDEO_INPUTS,
                "min_read_reduction": MIN_READ_REDUCTION,
                "gpu_decode_max_video_inputs": GPU_MAX_VIDEO_INPUTS,
                "fallback": "unwindowed",
                "envelope": "decode",
            },
            # Full em trechos paralelos (2.25.0, `render/chunks.py`): vídeo em até `MAX_PARALLEL_CHUNKS` processos com
            # emendas em cortes fora de camadas de imagem e vídeo, áudio numa passada só e junção sem recodificar. Sem
            # trechos possíveis, ou se falham em todos os modos de aceleração, a full sai num processo só;
            # `data.decode.chunks` informa quantos processos publicaram a full.
            "parallel_chunks": {
                "status": "available",
                "default": "on",
                "applies_to": ["render_full"],
                "max_chunks": MAX_PARALLEL_CHUNKS,
                "min_chunk_seconds": MIN_CHUNK_S,
                "seams": "segment_cuts_outside_media_layers",
                "single_process_when": ["short_timeline", "profile_filter", "unknown_frame_rate"],
                "fallback": "single_process",
                "envelope": "decode.chunks",
            },
            # Proxies (phase 4, F2/F3): `proxy build` é sempre explícito e só a preview os lê,
            # por `--proxy` (padrão `auto`); a full e a aprovação usam sempre os originais.
            # Parâmetros reais de `render/proxy.py`; `envelope` aponta `data.proxy` da preview.
            "proxy": {
                "status": proxy_build_status,
                "flag": "--proxy",
                "modes": list(PROXY_CHOICES),
                "default": "auto",
                "applies_to": ["render_preview"],
                "build_command": "proxy build",
                "automatic_build": False,
                "directory": PROXY_DIRECTORY,
                "eligibility": {
                    "source_kinds": ["video"],
                    "width_greater_than": PROXY_MAX_WIDTH,
                    "height_greater_than": PROXY_MAX_HEIGHT,
                    "match": "any_dimension",
                },
                "parameters": {
                    "version": PROXY_PARAMETERS_VERSION,
                    "max_width": PROXY_MAX_WIDTH,
                    "max_height": PROXY_MAX_HEIGHT,
                    "upscale": False,
                    "encoder": PROXY_VIDEO_ENCODER,
                    "preset": PROXY_PRESET,
                    "pixel_format": PROXY_PIXEL_FORMAT,
                    "gop": PROXY_GOP,
                    "crf": PROXY_CRF,
                    "audio": "copy",
                },
                "envelope": "proxy",
            },
        },
        "transcription": {
            "status": "available",
            # Tolerância observada no Whisper real; deriva maior falha sem
            # substituir o artefato vigente, com textos reconstruídos das palavras.
            "word_drift_tolerance_seconds": 0.5,
            "counters": [
                "discarded_word_count",
                "clamped_word_count",
                "discarded_segment_count",
            ],
        },
        "fonts": {
            "status": "available",
            # O plano aceita somente o nome humano; o validador resolve o
            # arquivo concreto e o grafo desenha com drawtext=fontfile=...
            # A origem varia por sistema e o fallback silencioso é sempre rejeitado.
            "input": "name",
            "renderer": "fontfile",
            "extensions": sorted(FONT_FILE_EXTENSIONS),
            "source": dependencies.font_lookup_source(),
            "registry": dependencies.font_registry_hives(),
            "fallback": "reject",
        },
        "limits": {
            "max_plan_bytes": MAX_PLAN_BYTES,
            "max_source_size_bytes": MAX_SOURCE_SIZE_BYTES,
            "max_source_duration_seconds": MAX_SOURCE_DURATION_SECONDS,
            "max_video_dimension": MAX_VIDEO_DIMENSION,
            "max_audio_window_seconds": MAX_AUDIO_WINDOW_SECONDS,
            "max_audio_windows": MAX_AUDIO_WINDOWS,
            "max_segments": MAX_SEGMENTS,
            "max_layers": MAX_LAYERS,
            "max_audio_tracks": MAX_AUDIO_TRACKS,
            "max_audio_track_gain_points": MAX_AUDIO_TRACK_GAIN_POINTS,
            "max_cuts": max_cut_boundaries,
            "max_cut_duration_seconds": MAX_CUT_DURATION_SECONDS,
            "motion_zoom_min": MOTION_ZOOM_MIN,
            "motion_zoom_max": MOTION_ZOOM_MAX,
            "reframe_max_keyframes": MAX_REFRAME_KEYFRAMES,
            "reframe_zoom_min": REFRAME_ZOOM_MIN,
            "reframe_zoom_max": REFRAME_ZOOM_MAX,
            "max_image_size_bytes": MAX_IMAGE_SIZE_BYTES,
            "max_image_dimension": MAX_IMAGE_DIMENSION,
            "max_timeline_duration_seconds": MAX_TIMELINE_DURATION_SECONDS,
            "max_full_width_default": DEFAULT_MAX_FULL_WIDTH,
            "max_full_width_min": MIN_MAX_FULL_WIDTH,
            "max_full_width_max": MAX_MAX_FULL_WIDTH,
            "max_full_width_step": MAX_FULL_WIDTH_STEP,
            "max_command_characters": dependencies.max_command_characters(),
            "whisper_word_drift_tolerance_seconds": 0.5,
            "jobs_in_parallel": 1,
        },
        "operations": operations,
        "recommendation": recommendation,
    }
