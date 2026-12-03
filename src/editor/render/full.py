"""Renderização final autorizada e publicação atômica da full do trabalho."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..integrity.approval import verify_approval
from ..plan.validation import (
    attach_ducking_speech,
    check_source_ids,
    source_warnings,
    load_validated_plan,
    read_workdir_plans,
    unreadable_plans_field,
)
from ..workdir import (
    ResolvedPlan,
    as_resolved_plan,
    ensure_sources_do_not_alias_output,
    prepare_full_layout,
    publish_full_atomic,
    relative_artifact_path,
)
from .chunks import ChunkedRenderUnavailable, plan_chunks, render_full_in_chunks
from .loudness import measure_timeline
from .preview import (
    DEFAULT_QUALITY,
    FULL_AUDIO_BITRATE,
    _quality_preset,
    _render_artifact,
    _require_renderable_canvas,
)


def render_full(
    workdir: str | Path | ResolvedPlan,
    accel: str = "none",
    quality: str = DEFAULT_QUALITY,
) -> dict[str, Any]:
    """Revalida a aprovação (plano e fontes, sem olhar a preview) e renderiza a timeline aprovada em `full.mp4`.

    `workdir` é a raiz do trabalho (plano da raiz) ou o `ResolvedPlan` escolhido por `--plan`: o plano, a
    aprovação que o libera e a `full.mp4` publicada são sempre os da mesma pasta, e outro plano nunca é
    lido nem gravado.

    O render sai em trechos paralelos (`render/chunks.py`, 2.25.0) quando a timeline permite; senão, ou se os trechos
    falham em todos os modos de aceleração, pelo mesmo corpo da preview, `_render_artifact` (janelas de decode, fallback,
    validação e publicação). `data.decode.chunks` diz quantos processos de vídeo publicaram a full (1 no render único).
    Aqui ficam a aprovação, o perfil final, a normalização e a escolha do caminho.

    Com `audio_processing.normalize_loudness` ligado, `measure_timeline` (`render/loudness.py`; decisões 2 a 4 da phase 15;
    antes do render único, ou em paralelo com o vídeo dos trechos) obtém o ganho estático que leva a sonoridade integrada
    ao alvo: reaproveita o ganho válido do
    cache da revisão ou, sem ele, mede o áudio codificado em malha fechada e o registra. O ganho entra no grafo da
    full e a sonoridade (a medida na malha ou a guardada no cache) volta em `data.audio.loudness`, com o aviso quando
    fica a mais de 1 LU do alvo; sem normalização o campo não existe e o grafo é o de antes. Como o ganho, o
    resultado não é conteúdo editorial: fica fora do plano, do hash e de `approval.json`.

    `quality` (`standard`|`high`|`max`, decisão 20) escolhe só o preset do encoder: não é conteúdo
    editorial, então fica fora do plano, do hash e de `approval.json`, e uma full renderizada com outra
    qualidade continua válida contra a mesma aprovação. Valor fora da allowlist é recusado antes de
    qualquer leitura.

    O áudio da full sai em AAC 192k (`FULL_AUDIO_BITRATE`; a preview e a revisão ficam em 128k): o teto do
    limiter vale para o MP4 codificado e o 192k reduz o excesso de pico do AAC. Como a qualidade, o bitrate
    não é conteúdo editorial e fica fora do plano, do hash e da aprovação.
    """

    # Allowlist na borda do núcleo, antes de ler o trabalho; a CLI já restringe por `choices`.
    _quality_preset(quality)
    plan = as_resolved_plan(workdir)
    # `plans/` inseguro recusa antes de ler o plano; conflito de source_id com outro plano recusa depois da
    # validação e antes de qualquer gravação; plano ilegível só avisa.
    scan = read_workdir_plans(plan)
    document, validation = load_validated_plan(plan)
    unreadable = check_source_ids(scan)
    layout = prepare_full_layout(plan)
    ensure_sources_do_not_alias_output(
        [Path(str(record["path"])) for record in validation["sources"]],
        layout.destination,
        "full",
    )
    approval = verify_approval(plan, validation)
    # Depois da barreira de aprovação (`APPROVAL_STALE` vence) e antes da medição e do render: com ducking, lê a fala da
    # análise das fontes de voz (`ANALYSIS_REQUIRED`/`ANALYSIS_STALE`), sem gravar nada.
    attach_ducking_speech(plan.root, document, validation)

    # O canvas da full é o que `plan validate` informou em `data.profile` (mesma função,
    # `schema.canvas_dimensions`): tamanho fixo de plataforma em 9:16, 1:1 e 4:5 e, no 16:9,
    # a largura da primeira fonte limitada por `max_full_width`, sem upscale e alinhada a 16 (canvas
    # legado, mantido enquanto a checagem do MP4 o aceita) e, onde seria recusado, alinhada a 32.
    canvas_width, canvas_height = _require_renderable_canvas(
        int(validation["profile"]["full_width"]),
        int(validation["profile"]["full_height"]),
        "full",
    )
    # Trechos paralelos (2.25.0, `render/chunks.py`): o vídeo em até `MAX_PARALLEL_CHUNKS` processos com emendas em
    # cortes e o áudio numa passada só, medida e codificada enquanto o vídeo roda. Sem trechos possíveis (timeline curta,
    # sem taxa de quadros, `profile.filter`) ou se eles falham em todos os modos, a full sai pelo render num processo só,
    # o de sempre. Os dois caminhos publicam os mesmos quadros crus (grade do plano) e o mesmo áudio do plano.
    chunks = plan_chunks(document, validation)
    measured: list[Any] = []

    def gain_once() -> Any:
        if not measured:
            measured.append(measure_timeline(document, validation, layout))
        return measured[0]

    decode: dict[str, Any] | None = None
    if chunks is not None:
        try:
            metadata, used_accel, decode, gain = render_full_in_chunks(
                document,
                validation,
                layout,
                chunks,
                canvas_width=canvas_width,
                canvas_height=canvas_height,
                accel=accel,
                quality=quality,
                measure_gain=gain_once,
                publish=publish_full_atomic,
            )
        except ChunkedRenderUnavailable:
            decode = None
    if decode is None:
        gain = gain_once()
        metadata, used_accel, decode = _render_artifact(
            document,
            validation,
            layout,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
            accel=accel,
            publish=publish_full_atomic,
            max_dimension=None,
            artifact_name="full",
            quality=quality,
            audio_bitrate=FULL_AUDIO_BITRATE,
            audio_gain_db=None if gain is None else gain.gain_db,
        )
        decode = {**decode, "chunks": 1}

    return {
        "artifact_path": str(layout.destination),
        "relative_artifact_path": relative_artifact_path(layout),
        "plan_sha256": validation["plan_sha256"],
        "timeline_duration_seconds": float(validation["timeline"]["duration_seconds"]),
        "duration_seconds": round(metadata.duration_seconds, 6),
        "approval": {
            "approved_at": approval["approved_at"],
            "plan_sha256": approval["plan_sha256"],
        },
        "source_count": validation["source_count"],
        "segment_count": validation["segment_count"],
        "cut_count": validation["cut_count"],
        "layer_count": validation["layer_count"],
        "profile": validation["profile"],
        "video": {
            "codec": metadata.video_codec,
            "accel": used_accel,
            "quality": quality,
            "width": metadata.video_width,
            "height": metadata.video_height,
            "frame_rate": metadata.video_frame_rate,
            "max_dimension": max(metadata.video_width or 0, metadata.video_height or 0),
        },
        "audio": {
            "present": metadata.audio_codec is not None,
            "codec": metadata.audio_codec,
            **({} if gain is None else {"loudness": gain.envelope()}),
        },
        "decode": decode,
        # Aditivo: os avisos das fontes pela regra única do `plan validate` (`source_warnings`); ausente sem aviso.
        **({"warnings": warnings} if (warnings := source_warnings(validation["sources"])) else {}),
        **unreadable_plans_field(unreadable),
    }
