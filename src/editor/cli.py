"""Parser e handler central da CLI local do editor."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

from .analysis.audio import analyze_audio
from .analysis.captions import (
    SUGGEST_MAX_CHARS_DEFAULT,
    SUGGEST_MAX_CHARS_MAX,
    SUGGEST_MAX_CHARS_MIN,
    SUGGEST_MAX_DURATION_DEFAULT_S,
    SUGGEST_MAX_DURATION_MAX_S,
    SUGGEST_MAX_DURATION_MIN_S,
    suggest_captions,
)
from .analysis.cuts import (
    CUTS_MAX_PAUSE_KEEP_DEFAULT_S,
    CUTS_MIN_KEEP_DEFAULT_S,
    CUTS_MIN_PAUSE_DEFAULT_S,
    CUTS_PAD_AFTER_DEFAULT_S,
    CUTS_PAD_BEFORE_DEFAULT_S,
    suggest_cuts,
)
from .analysis.frames import extract_frames, extract_timeline_frames, timeline_source_id
from .analysis.transcription import analyze_transcription
from .capabilities import collect_capabilities
from .contracts import (
    CLI_VERSION,
    EXIT_CODES,
    CliError,
    error_envelope,
    serialize_envelope,
    success_envelope,
)
from .integrity.approval import approve_workdir, verify_approval
from .plan.validation import (
    check_source_ids,
    load_validated_plan,
    read_workdir_plans,
    unreadable_plans_field,
    validate_plan,
)
from .normalize import normalize_source
from .render.full import render_full
from .render.preview import ACCEL_CHOICES, DEFAULT_QUALITY, PROXY_CHOICES, QUALITY_CHOICES, render_preview
from .render.proxy import build_proxies
from .render.subtitles import SUBTITLE_FORMATS, subtitle_document
from .ui.instance import clean_ui, start_ui, stop_ui
from .workdir import (
    ResolvedPlan,
    as_resolved_plan,
    derive_source_id,
    init_workdir,
    prepare_captions_layout,
    publish_captions_atomic,
    relative_artifact_path,
    resolve_plan,
    resolve_workdir,
)


class HelpRequested(Exception):
    """Sinal interno para encerrar ajuda sem deixar `argparse` emitir traceback."""


class CliArgumentParser(argparse.ArgumentParser):
    """Parser que transforma falhas de sintaxe em erro de domínio controlado."""

    def error(self, message: str) -> None:
        """Converte erro do parser em código estável tratado pelo handler central."""

        raise CliError(
            code="ARGUMENT_INVALID",
            message="Argumentos inválidos.",
            exit_code=EXIT_CODES["ARGUMENT"],
        )

    def exit(self, status: int = 0, message: str | None = None) -> None:
        """Emite ajuda no fluxo humano e evita `SystemExit` antes do handler."""

        if message:
            stream = sys.stdout if status == 0 else sys.stderr
            stream.write(message)
        raise HelpRequested(status)


def _add_json_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--json` no subparser sem sobrescrever o sinalizador informado na raiz."""

    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )


def _add_workdir_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--workdir` opcional com default para o diretório atual, como nos longos."""

    parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")


def _add_plan_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--plan` opcional: escolhe `plans/<nome>/plan.json`; sem ele, vale o `plan.json` da raiz (2.2.1)."""

    parser.add_argument(
        "--plan",
        required=False,
        default=None,
        help="nome do plano em plans/<nome>/plan.json (padrão: plan.json da raiz do trabalho)",
    )


def _add_frames_origin_arguments(parser: argparse.ArgumentParser) -> None:
    """Origem dos frames, uma e só uma: um arquivo (`--input`) ou a montagem do plano (`--timeline`, com `--plan`).

    `--timeline` substitui a extração sobre uma `preview.mp4` exportada na auditoria do agente; `--plan` só vale com ele.
    """

    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument("--input", help="arquivo local MP4 ou MOV com vídeo H.264 ou HEVC")
    origin.add_argument(
        "--timeline",
        action="store_true",
        help="quadros compostos da montagem do plano no canvas da full, sem exportar preview",
    )
    _add_plan_argument(parser)


def _resolved_plan(args: argparse.Namespace) -> ResolvedPlan:
    """Resolve o trabalho e o plano de `--plan` antes de qualquer leitura ou gravação do comando."""

    return resolve_plan(resolve_workdir(args.workdir), args.plan)


def export_captions(workdir: str | Path | ResolvedPlan, fmt: str) -> dict[str, Any]:
    """Exporta as legendas posicionadas do plano aprovado em `captions.srt` ou `captions.vtt` (`render captions`).

    Única escrita do grupo de legendas: `captions suggest` só lê. Ordem das checagens, para o erro mais
    barato e mais informativo vir primeiro e nada ser gravado antes da última: formato (`ARGUMENT_INVALID`);
    `plans/` inseguro; validação do plano (`PLAN_INVALID`); conflito de `source_id` com outro plano; barreira de
    aprovação, a mesma da full (`APPROVAL_REQUIRED`, `APPROVAL_STALE`); plano sem legenda posicionada
    (`CAPTIONS_REQUIRED`); destino não regular (`OUTPUT_INVALID`); e só então a serialização e a publicação atômica.
    Os tempos são os de `validation["captions"]["occurrences"]`, sem recálculo (`render/subtitles.py`); os itens
    `unplaced` ficam fora do arquivo e voltam em `warnings`. Não renderiza mídia, não toca em `approval.json`,
    `plan.json`, `preview.mp4` nem `full.mp4`, e a aprovação continua valendo.
    """

    if fmt not in SUBTITLE_FORMATS:
        raise CliError("ARGUMENT_INVALID", "O formato de legenda deve ser srt ou vtt.", EXIT_CODES["ARGUMENT"])
    plan = as_resolved_plan(workdir)
    scan = read_workdir_plans(plan)
    document, validation = load_validated_plan(plan)
    unreadable = check_source_ids(scan)
    verify_approval(plan, validation)
    captions = validation.get("captions") or {"occurrences": [], "unplaced": []}
    if not captions["occurrences"]:
        raise CliError(
            "CAPTIONS_REQUIRED",
            "O plano não tem legenda posicionada na timeline para exportar.",
            EXIT_CODES["STATE"],
        )
    layout = prepare_captions_layout(plan, fmt)
    publish_captions_atomic(layout, subtitle_document(fmt, captions["occurrences"], document["captions"]["items"]))
    unplaced = list(captions["unplaced"])
    return {
        "artifact_path": str(layout.destination),
        "relative_artifact_path": relative_artifact_path(layout),
        "format": fmt,
        "cue_count": len(captions["occurrences"]),
        "plan_sha256": validation["plan_sha256"],
        "warnings": [{"code": "CAPTIONS_UNPLACED", "items": unplaced}] if unplaced else [],
        **unreadable_plans_field(unreadable),
    }


def _add_accel_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--accel` nos renders; `gpu` usa decode CUDA e NVENC com fallback para CPU."""

    parser.add_argument(
        "--accel",
        choices=ACCEL_CHOICES,
        default="none",
        help="aceleração do render, padrão: none (CPU); gpu usa NVIDIA e cai para CPU se falhar",
    )


def _add_quality_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--quality` só na full (decisão 20); a preview não recebe a opção e usa sempre `standard`."""

    parser.add_argument(
        "--quality",
        choices=QUALITY_CHOICES,
        default=DEFAULT_QUALITY,
        help="preset de qualidade do vídeo da full, padrão: standard; high e max geram arquivos maiores e mais fiéis",
    )


def _add_proxy_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--proxy` só na preview (decisão 10); a full não recebe a opção e nunca lê proxy."""

    parser.add_argument(
        "--proxy",
        choices=PROXY_CHOICES,
        default="auto",
        help="leitura de proxies, padrão: auto (usa proxy válido de cada fonte); off lê só os originais",
    )


def _add_source_id_argument(parser: argparse.ArgumentParser) -> None:
    """Registra `--source-id` opcional derivado do basename do `--input`, como nos longos."""

    parser.add_argument("--source-id", required=False, default=None, help="identificador seguro da fonte (padrão: basename do --input)")


def register_shortcut_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Registra atalhos planos como equivalentes exatos aos canônicos, sem mudar os longos."""

    # Atalho `audio` equivale a `analyze audio`; o envelope usa o nome canônico.
    audio_shortcut = subparsers.add_parser(
        "audio",
        help="atalho para analyze audio",
        description="atalho para analyze audio",
    )
    _add_workdir_argument(audio_shortcut)
    _add_source_id_argument(audio_shortcut)
    audio_shortcut.add_argument("--input", required=True, help="arquivo local MP4, MOV, MP3 ou WAV")
    audio_shortcut.add_argument(
        "--window-s",
        type=float,
        default=1.0,
        help="duração das janelas em segundos, padrão: 1",
    )
    _add_json_argument(audio_shortcut)
    # Atalho `transcribe` equivale a `analyze transcribe`; o envelope usa o nome canônico.
    transcribe_shortcut = subparsers.add_parser(
        "transcribe",
        help="atalho para analyze transcribe",
        description="atalho para analyze transcribe",
    )
    _add_workdir_argument(transcribe_shortcut)
    _add_source_id_argument(transcribe_shortcut)
    transcribe_shortcut.add_argument("--input", required=True, help="arquivo local MP4, MOV, MP3 ou WAV")
    transcribe_shortcut.add_argument(
        "--language",
        default="auto",
        help="idioma da transcrição ou auto, padrão: auto",
    )
    transcribe_shortcut.add_argument(
        "--model",
        help="nome ou diretório de modelo Whisper local validado",
    )
    transcribe_shortcut.add_argument(
        "--device",
        choices=("auto", "cpu", "cuda"),
        default="auto",
        help="dispositivo de processamento, padrão: auto",
    )
    _add_json_argument(transcribe_shortcut)
    # Atalho `frames` equivale a `extract frames`; o envelope usa o nome canônico.
    frames_shortcut = subparsers.add_parser(
        "frames",
        help="atalho para extract frames",
        description="atalho para extract frames",
    )
    _add_workdir_argument(frames_shortcut)
    frames_shortcut.add_argument("--source-id", required=False, default=None, help="identificador seguro da fonte (padrão: basename do --input; com --timeline, timeline ou timeline-<plano>)")
    _add_frames_origin_arguments(frames_shortcut)
    frames_selection = frames_shortcut.add_mutually_exclusive_group(required=True)
    frames_selection.add_argument(
        "--timestamps",
        help="timestamps em segundos separados por vírgula",
    )
    frames_selection.add_argument(
        "--interval-s",
        help="intervalo regular em segundos",
    )
    frames_shortcut.add_argument("--start-s", help="início do intervalo, padrão: 0")
    frames_shortcut.add_argument(
        "--end-s",
        help="fim exclusivo do intervalo, padrão: duração da fonte",
    )
    _add_json_argument(frames_shortcut)
    # Atalho `validate` equivale a `plan validate`; o envelope usa o nome canônico.
    validate_shortcut = subparsers.add_parser(
        "validate",
        help="atalho para plan validate",
        description="atalho para plan validate",
    )
    _add_workdir_argument(validate_shortcut)
    _add_plan_argument(validate_shortcut)
    _add_json_argument(validate_shortcut)
    # Atalho `preview` equivale a `render preview`; o envelope usa o nome canônico.
    preview_shortcut = subparsers.add_parser(
        "preview",
        help="atalho para render preview",
        description="atalho para render preview",
    )
    _add_workdir_argument(preview_shortcut)
    _add_plan_argument(preview_shortcut)
    _add_accel_argument(preview_shortcut)
    _add_proxy_argument(preview_shortcut)
    _add_json_argument(preview_shortcut)
    # Atalho `full` equivale a `render full`; o envelope usa o nome canônico.
    full_shortcut = subparsers.add_parser(
        "full",
        help="atalho para render full",
        description="atalho para render full",
    )
    _add_workdir_argument(full_shortcut)
    _add_plan_argument(full_shortcut)
    _add_accel_argument(full_shortcut)
    _add_quality_argument(full_shortcut)
    _add_json_argument(full_shortcut)


def build_parser() -> CliArgumentParser:
    """Cria o parser raiz e registra os comandos locais já implementados."""

    parser = CliArgumentParser(
        prog="editor",
        description="CLI local, não interativa, para análise e edição linear de vídeo.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="retorna resultados de máquina em JSON pelo stdout",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="exibe a versão da CLI",
    )
    subparsers = parser.add_subparsers(
        dest="command",
        title="comandos",
        metavar="COMMAND",
    )
    capabilities_parser = subparsers.add_parser(
        "capabilities",
        help="consulta capacidades locais sem editar arquivos ou fazer rede",
        description="consulta capacidades locais sem editar arquivos ou fazer rede",
    )
    # Permite o contrato documentado `editor capabilities --json` sem sobrescrever
    # um `--json` informado antes do subcomando na raiz do parser.
    capabilities_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o inventário estruturado em JSON pelo stdout",
    )
    init_parser = subparsers.add_parser(
        "init",
        help="prepara a estrutura técnica do trabalho sem criar estado editorial",
        description="prepara o diretório de trabalho sem escolher fontes ou criar artefatos",
    )
    init_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    init_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    analyze_parser = subparsers.add_parser(
        "analyze",
        help="analisa fontes locais sem alterar os originais",
        description="analisa fontes locais sem alterar os originais",
    )
    analyze_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    analyze_subparsers = analyze_parser.add_subparsers(
        dest="analyze_command",
        title="análises",
        metavar="ANALYSIS",
    )
    audio_parser = analyze_subparsers.add_parser(
        "audio",
        help="gera análise de loudness, níveis por janela e silêncio",
        description="gera análise local de áudio com guardrails de mídia",
    )
    audio_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    audio_parser.add_argument("--source-id", required=False, default=None, help="identificador seguro da fonte (padrão: basename do --input)")
    audio_parser.add_argument("--input", required=True, help="arquivo local MP4, MOV, MP3 ou WAV")
    audio_parser.add_argument(
        "--window-s",
        type=float,
        default=1.0,
        help="duração das janelas em segundos, padrão: 1",
    )
    audio_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    transcribe_parser = analyze_subparsers.add_parser(
        "transcribe",
        help="gera transcrição local com timestamps por palavra",
        description="gera transcrição local sem enviar a fonte para a rede",
    )
    transcribe_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    transcribe_parser.add_argument("--source-id", required=False, default=None, help="identificador seguro da fonte (padrão: basename do --input)")
    transcribe_parser.add_argument("--input", required=True, help="arquivo local MP4, MOV, MP3 ou WAV")
    transcribe_parser.add_argument(
        "--language",
        default="auto",
        help="idioma da transcrição ou auto, padrão: auto",
    )
    transcribe_parser.add_argument(
        "--model",
        help="nome ou diretório de modelo Whisper local validado",
    )
    transcribe_parser.add_argument(
        "--device",
        choices=("auto", "cpu", "cuda"),
        default="auto",
        help="dispositivo de processamento, padrão: auto",
    )
    transcribe_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    extract_parser = subparsers.add_parser(
        "extract",
        help="extrai evidências visuais de fontes locais",
        description="extrai frames de vídeo sem alterar a fonte original",
    )
    extract_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    extract_subparsers = extract_parser.add_subparsers(
        dest="extract_command",
        title="extrações",
        metavar="EXTRACTION",
    )
    frames_parser = extract_subparsers.add_parser(
        "frames",
        help="extrai PNGs por timestamps explícitos ou intervalo regular",
        description="extrai frames de vídeo e publica um manifesto temporal",
    )
    frames_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    frames_parser.add_argument("--source-id", required=False, default=None, help="identificador seguro da fonte (padrão: basename do --input; com --timeline, timeline ou timeline-<plano>)")
    _add_frames_origin_arguments(frames_parser)
    selection = frames_parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--timestamps",
        help="timestamps em segundos separados por vírgula",
    )
    selection.add_argument(
        "--interval-s",
        help="intervalo regular em segundos",
    )
    frames_parser.add_argument("--start-s", help="início do intervalo, padrão: 0")
    frames_parser.add_argument(
        "--end-s",
        help="fim exclusivo do intervalo, padrão: duração da fonte",
    )
    frames_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    plan_parser = subparsers.add_parser(
        "plan",
        help="valida o plano linear do trabalho sem renderizar",
        description="valida plan.json e calcula a timeline linear sem renderizar",
    )
    plan_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    plan_subparsers = plan_parser.add_subparsers(
        dest="plan_command",
        title="operações de plano",
        metavar="OPERATION",
    )
    validate_parser = plan_subparsers.add_parser(
        "validate",
        help="valida exclusivamente plan.json no diretório de trabalho",
        description="valida exclusivamente plan.json no diretório de trabalho",
    )
    validate_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    _add_plan_argument(validate_parser)
    validate_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    approve_parser = subparsers.add_parser(
        "approve",
        help="registra a aprovação do plano e das fontes por hash",
        description="valida o plano e publica approval.json (v2, sem preview) com os hashes do plano e das fontes",
    )
    approve_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    _add_plan_argument(approve_parser)
    approve_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    render_parser = subparsers.add_parser(
        "render",
        help="renderiza artefatos locais a partir do plano validado",
        description="renderiza artefatos locais a partir do plano validado",
    )
    render_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    render_subparsers = render_parser.add_subparsers(
        dest="render_command",
        title="renders",
        metavar="RENDER",
    )
    preview_parser = render_subparsers.add_parser(
        "preview",
        help="gera ou substitui a única preview.mp4 do trabalho",
        description="gera ou substitui preview.mp4 a partir de um plano validado",
    )
    preview_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    _add_plan_argument(preview_parser)
    _add_accel_argument(preview_parser)
    _add_proxy_argument(preview_parser)
    preview_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    full_parser = render_subparsers.add_parser(
        "full",
        help="gera ou substitui a full.mp4 após validar a aprovação vigente",
        description="valida aprovação, fontes e plano antes de gerar full.mp4",
    )
    full_parser.add_argument("--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)")
    _add_plan_argument(full_parser)
    _add_accel_argument(full_parser)
    _add_quality_argument(full_parser)
    full_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    captions_export_parser = render_subparsers.add_parser(
        "captions",
        help="exporta as legendas do plano aprovado em captions.srt ou captions.vtt",
        description="valida a aprovação vigente e publica captions.srt ou captions.vtt na pasta do plano",
    )
    captions_export_parser.add_argument(
        "--workdir", required=False, default=None, help="diretório absoluto do trabalho (padrão: diretório atual)"
    )
    _add_plan_argument(captions_export_parser)
    captions_export_parser.add_argument(
        "--format",
        required=True,
        choices=SUBTITLE_FORMATS,
        help="formato do arquivo de legenda: srt ou vtt",
    )
    captions_export_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="retorna o resultado estruturado em JSON pelo stdout",
    )
    # Grupo `source`: porta de entrada permissiva (MEDIA-03), que converte qualquer mídia decodificável numa fonte
    # do contrato em `sources/derived/`.
    source_parser = subparsers.add_parser(
        "source",
        help="converte arquivos de qualquer formato em fontes aceitas pelo editor",
        description="operações sobre arquivos de fonte antes do plano",
    )
    _add_json_argument(source_parser)
    source_subparsers = source_parser.add_subparsers(
        dest="source_command",
        title="operações de fonte",
        metavar="OPERATION",
    )
    normalize_parser = source_subparsers.add_parser(
        "normalize",
        help="cria sources/derived/<id> dentro do contrato a partir de qualquer mídia que o FFmpeg leia",
        description=(
            "converte vídeo, áudio ou imagem de qualquer formato decodificável numa cópia aceita pelo plano, "
            "aplicando rotação, taxa constante e pixel quadrado; o original não é alterado"
        ),
    )
    _add_workdir_argument(normalize_parser)
    _add_source_id_argument(normalize_parser)
    normalize_parser.add_argument("--input", required=True, help="arquivo local de mídia em qualquer formato")
    normalize_parser.add_argument(
        "--audio-stream",
        type=int,
        default=0,
        help="faixa de áudio usada, contando a partir de 0 entre as faixas de áudio (padrão: 0)",
    )
    _add_json_argument(normalize_parser)
    # Grupo `proxy`: cache explícito de proxies leves usado só pela preview (spec da phase 4, F2).
    proxy_parser = subparsers.add_parser(
        "proxy",
        help="gera proxies leves das fontes de vídeo para acelerar a preview",
        description="gera e reutiliza proxies das fontes de vídeo do plano validado",
    )
    _add_json_argument(proxy_parser)
    proxy_subparsers = proxy_parser.add_subparsers(
        dest="proxy_command",
        title="operações de proxy",
        metavar="OPERATION",
    )
    proxy_build_parser = proxy_subparsers.add_parser(
        "build",
        help="cria ou reutiliza proxy/<id>.mp4 das fontes maiores que 1280x720",
        description="cria ou reutiliza proxies H.264 até 1280x720 das fontes de vídeo do plano",
    )
    _add_workdir_argument(proxy_build_parser)
    _add_plan_argument(proxy_build_parser)
    proxy_build_parser.add_argument(
        "--source-id",
        action="append",
        dest="source_ids",
        default=None,
        metavar="ID",
        help="restringe a uma fonte do plano; repetível (padrão: todas)",
    )
    _add_json_argument(proxy_build_parser)
    # Grupo `captions`: fala original em frases curtas para o agente traduzir (spec da phase 6, F1).
    captions_parser = subparsers.add_parser(
        "captions",
        help="prepara legendas a partir da transcrição publicada, sem escrever no trabalho",
        description="operações somente leitura de apoio às legendas das falas estrangeiras",
    )
    _add_json_argument(captions_parser)
    captions_subparsers = captions_parser.add_subparsers(
        dest="captions_command",
        title="operações de legenda",
        metavar="OPERATION",
    )
    captions_suggest_parser = captions_subparsers.add_parser(
        "suggest",
        help="quebra a fala original da fonte em frases curtas com tempos",
        description=(
            "lê a transcrição publicada da fonte e devolve a fala original em frases curtas, "
            "com tempos da fonte e por palavra, para o agente traduzir; não escreve arquivo"
        ),
    )
    _add_workdir_argument(captions_suggest_parser)
    captions_suggest_parser.add_argument(
        "--source-id",
        required=True,
        help="identificador da fonte já transcrita por analyze transcribe",
    )
    captions_suggest_parser.add_argument(
        "--start-s",
        help="início da janela em segundos, padrão: 0; entra a palavra que começa a partir daqui",
    )
    captions_suggest_parser.add_argument(
        "--end-s",
        help="fim exclusivo da janela em segundos, padrão: fim da transcrição",
    )
    captions_suggest_parser.add_argument(
        "--max-chars",
        help=(
            f"máximo de caracteres por frase, padrão: {SUGGEST_MAX_CHARS_DEFAULT}, "
            f"de {SUGGEST_MAX_CHARS_MIN} a {SUGGEST_MAX_CHARS_MAX}"
        ),
    )
    captions_suggest_parser.add_argument(
        "--max-duration-s",
        help=(
            f"máximo de segundos por frase, padrão: {SUGGEST_MAX_DURATION_DEFAULT_S:g}, "
            f"de {SUGGEST_MAX_DURATION_MIN_S:g} a {SUGGEST_MAX_DURATION_MAX_S:g}"
        ),
    )
    _add_json_argument(captions_suggest_parser)
    # Grupo `cuts`: trechos a manter e candidatos a corte por pausa, vício e repetição, só leitura (spec da phase 16).
    cuts_parser = subparsers.add_parser(
        "cuts",
        help="sugere cortes de fala a partir da transcrição publicada, sem escrever no trabalho",
        description="operações somente leitura de apoio aos cortes de pausa, vício de fala e repetição",
    )
    _add_json_argument(cuts_parser)
    cuts_subparsers = cuts_parser.add_subparsers(
        dest="cuts_command",
        title="operações de corte",
        metavar="OPERATION",
    )
    cuts_suggest_parser = cuts_subparsers.add_parser(
        "suggest",
        help="devolve os trechos a manter pela regra de pausas e os candidatos a corte da fala",
        description=(
            "lê a transcrição publicada da fonte, confere que ela é da fonte atual e devolve, em tempos "
            "da fonte alinhados aos quadros, os trechos a manter pela regra de pausas e os candidatos "
            "a corte (pausas, vícios, repetições); só pausas viram trechos a manter; não escreve arquivo"
        ),
    )
    _add_workdir_argument(cuts_suggest_parser)
    cuts_suggest_parser.add_argument(
        "--source-id",
        required=True,
        help="identificador da fonte já transcrita por analyze transcribe",
    )
    cuts_suggest_parser.add_argument(
        "--start-s",
        help="início da janela em segundos, padrão: 0; entra a palavra que começa a partir daqui",
    )
    cuts_suggest_parser.add_argument(
        "--end-s",
        help="fim exclusivo da janela em segundos, padrão: fim da transcrição",
    )
    cuts_suggest_parser.add_argument(
        "--min-pause-s",
        help=f"pausa mínima entre palavras que separa dois trechos, padrão: {CUTS_MIN_PAUSE_DEFAULT_S:g}",
    )
    cuts_suggest_parser.add_argument(
        "--pad-before-s",
        help=f"folga antes da primeira palavra do trecho, padrão: {CUTS_PAD_BEFORE_DEFAULT_S:g}",
    )
    cuts_suggest_parser.add_argument(
        "--pad-after-s",
        help=f"folga depois da última palavra do trecho, padrão: {CUTS_PAD_AFTER_DEFAULT_S:g}",
    )
    cuts_suggest_parser.add_argument(
        "--max-pause-keep-s",
        help=(
            "teto da pausa mantida: se a pausa seguinte passa disto, o trecho termina exatamente isto "
            f"depois da última palavra, padrão: {CUTS_MAX_PAUSE_KEEP_DEFAULT_S:g}"
        ),
    )
    cuts_suggest_parser.add_argument(
        "--min-keep-s",
        help=(
            "duração mínima do trecho a manter, medida depois da grade; mais curto vira candidato "
            f"short_keep, padrão: {CUTS_MIN_KEEP_DEFAULT_S:g}"
        ),
    )
    _add_json_argument(cuts_suggest_parser)
    # Grupo `ui`: interface de revisão no navegador, aberta pela IA e encerrada por ela (spec da phase 7, F1), e a
    # limpeza explícita do cache da revisão com a interface parada (spec da phase 9, decisão 6).
    ui_parser = subparsers.add_parser(
        "ui",
        help="abre e encerra a interface de revisão da montagem no navegador e limpa o cache dela",
        description=(
            "abre e encerra o servidor local da interface de revisão, uma instância por trabalho, e apaga o cache "
            "da revisão com a interface parada"
        ),
    )
    _add_json_argument(ui_parser)
    ui_subparsers = ui_parser.add_subparsers(
        dest="ui_command",
        title="operações da interface",
        metavar="OPERATION",
    )
    ui_start_parser = ui_subparsers.add_parser(
        "start",
        help="inicia o servidor local em segundo plano e abre o navegador",
        description=(
            "inicia o servidor local (127.0.0.1, porta livre) em segundo plano, devolve a URL com o token e "
            "abre o navegador padrão; com uma instância viva no trabalho, devolve a mesma URL"
        ),
    )
    _add_workdir_argument(ui_start_parser)
    ui_start_parser.add_argument(
        "--no-open",
        action="store_true",
        help="não abre o navegador; a URL segue no envelope",
    )
    _add_json_argument(ui_start_parser)
    ui_stop_parser = ui_subparsers.add_parser(
        "stop",
        help="encerra o servidor do trabalho e os FFmpeg filhos",
        description="encerra o servidor da interface e os processos FFmpeg filhos; sem instância, informa not_running",
    )
    _add_workdir_argument(ui_stop_parser)
    _add_json_argument(ui_stop_parser)
    ui_clean_parser = ui_subparsers.add_parser(
        "clean",
        help="apaga o cache da revisão (.tmp/.review-cache) com a interface parada",
        description=(
            "apaga só o conteúdo próprio de .tmp/.review-cache; nunca toca fontes, plano, aprovação, preview, full nem proxy/. "
            "Com a interface do trabalho aberta recusa com UI_CLEAN_RUNNING: rode ui stop antes. "
            "Não limpe logo depois da full.mp4: o cliente pode reprovar a full e a revisão recomeça"
        ),
    )
    _add_workdir_argument(ui_clean_parser)
    _add_json_argument(ui_clean_parser)
    register_shortcut_parsers(subparsers)
    return parser


def write_json(payload: dict[str, object]) -> None:
    """Escreve exatamente um envelope JSON no stdout, sem misturar logs humanos."""

    sys.stdout.write(f"{serialize_envelope(payload)}\n")


def configure_output_encoding() -> None:
    """Fixa stdout e stderr em UTF-8 para preservar o contrato JSON no Windows."""

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            # Test doubles e streams já fechados podem não expor reconfigure.
            continue


def effective_source_id(explicit: str | None, input_path: str) -> str:
    """Devolve o source-id informado ou o derivado do input, mantendo o erro público estável."""

    if explicit is not None:
        return explicit
    return derive_source_id(input_path)


def handle_error(error: CliError, json_output: bool) -> int:
    """Publica erro estruturado ou diagnóstico curto conforme o modo solicitado."""

    if json_output:
        write_json(error_envelope(error))
    else:
        sys.stderr.write(f"{error.message}\n")
    return error.exit_code


def main(argv: Sequence[str] | None = None) -> int:
    """Executa a borda da CLI, despacha capacidades e mantém exceções internas fora da resposta pública."""

    configure_output_encoding()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in raw_args

    try:
        args = build_parser().parse_args(raw_args)
        if args.version:
            if args.json_output:
                write_json(success_envelope("version", {"version": CLI_VERSION}))
            else:
                sys.stdout.write(f"editor {CLI_VERSION}\n")
            return 0

        if args.command == "capabilities":
            # O inventário é sempre estruturado para que agentes não dependam de
            # texto humano, mesmo quando o operador omite o sinalizador `--json`.
            write_json(success_envelope("capabilities", collect_capabilities()))
            return 0

        if args.command == "init":
            result = init_workdir(resolve_workdir(args.workdir))
            write_json(success_envelope("init", result))
            return 0

        if (args.command == "analyze" and args.analyze_command == "audio") or args.command == "audio":
            result = analyze_audio(
                workdir=resolve_workdir(args.workdir),
                source_id=effective_source_id(args.source_id, args.input),
                input_path=args.input,
                window_seconds=args.window_s,
            )
            write_json(success_envelope("analyze audio", result))
            return 0

        if (args.command == "analyze" and args.analyze_command == "transcribe") or args.command == "transcribe":
            result = analyze_transcription(
                workdir=resolve_workdir(args.workdir),
                source_id=effective_source_id(args.source_id, args.input),
                input_path=args.input,
                language=args.language,
                model=args.model,
                device=args.device,
            )
            write_json(success_envelope("analyze transcribe", result))
            return 0

        if ((args.command == "extract" and args.extract_command == "frames") or args.command == "frames") and args.timeline:
            plan = _resolved_plan(args)
            result = extract_timeline_frames(
                plan,
                args.source_id if args.source_id is not None else timeline_source_id(plan),
                timestamps=args.timestamps,
                interval_seconds=args.interval_s,
                start_seconds=args.start_s,
                end_seconds=args.end_s,
            )
            write_json(success_envelope("extract frames", result))
            return 0

        if (args.command == "extract" and args.extract_command == "frames") or args.command == "frames":
            if args.plan is not None:
                raise CliError(code="ARGUMENT_INVALID", message="--plan só pode ser usado com --timeline.",
                               exit_code=EXIT_CODES["ARGUMENT"])
            result = extract_frames(
                workdir=resolve_workdir(args.workdir),
                source_id=effective_source_id(args.source_id, args.input),
                input_path=args.input,
                timestamps=args.timestamps,
                interval_seconds=args.interval_s,
                start_seconds=args.start_s,
                end_seconds=args.end_s,
            )
            write_json(success_envelope("extract frames", result))
            return 0

        if (args.command == "plan" and args.plan_command == "validate") or args.command == "validate":
            result = validate_plan(_resolved_plan(args))
            write_json(success_envelope("plan validate", result))
            return 0

        if args.command == "approve":
            result = approve_workdir(_resolved_plan(args))
            write_json(success_envelope("approve", result))
            return 0

        if (args.command == "render" and args.render_command == "preview") or args.command == "preview":
            result = render_preview(_resolved_plan(args), accel=args.accel, proxy=args.proxy)
            write_json(success_envelope("render preview", result))
            return 0

        if (args.command == "render" and args.render_command == "full") or args.command == "full":
            result = render_full(_resolved_plan(args), accel=args.accel, quality=args.quality)
            write_json(success_envelope("render full", result))
            return 0

        if args.command == "render" and args.render_command == "captions":
            result = export_captions(_resolved_plan(args), args.format)
            write_json(success_envelope("render captions", result))
            return 0

        if args.command == "source" and args.source_command == "normalize":
            result = normalize_source(
                resolve_workdir(args.workdir),
                args.input,
                effective_source_id(args.source_id, args.input),
                audio_stream=args.audio_stream,
            )
            write_json(success_envelope("source normalize", result))
            return 0

        if args.command == "proxy" and args.proxy_command == "build":
            result = build_proxies(_resolved_plan(args), args.source_ids)
            write_json(success_envelope("proxy build", result))
            return 0

        if args.command == "captions" and args.captions_command == "suggest":
            result = suggest_captions(
                resolve_workdir(args.workdir),
                args.source_id,
                start_s=args.start_s,
                end_s=args.end_s,
                max_chars=args.max_chars,
                max_duration_s=args.max_duration_s,
            )
            write_json(success_envelope("captions suggest", result))
            return 0

        if args.command == "cuts" and args.cuts_command == "suggest":
            result = suggest_cuts(
                resolve_workdir(args.workdir),
                args.source_id,
                start_s=args.start_s,
                end_s=args.end_s,
                min_pause_s=args.min_pause_s,
                pad_before_s=args.pad_before_s,
                pad_after_s=args.pad_after_s,
                max_pause_keep_s=args.max_pause_keep_s,
                min_keep_s=args.min_keep_s,
            )
            write_json(success_envelope("cuts suggest", result))
            return 0

        if args.command == "ui" and args.ui_command == "start":
            result = start_ui(resolve_workdir(args.workdir), open_browser=not args.no_open)
            write_json(success_envelope("ui start", result))
            return 0

        if args.command == "ui" and args.ui_command == "stop":
            result = stop_ui(resolve_workdir(args.workdir))
            write_json(success_envelope("ui stop", result))
            return 0

        if args.command == "ui" and args.ui_command == "clean":
            result = clean_ui(resolve_workdir(args.workdir))
            write_json(success_envelope("ui clean", result))
            return 0

        if args.command is None:
            raise CliError(
                code="ARGUMENT_INVALID",
                message="Informe um subcomando.",
                exit_code=EXIT_CODES["ARGUMENT"],
            )

        raise CliError(
            code="ARGUMENT_INVALID",
            message="Comando ou análise indisponível nesta versão.",
            exit_code=EXIT_CODES["ARGUMENT"],
        )
    except HelpRequested as signal:
        return int(signal.args[0]) if signal.args else 0
    except CliError as error:
        return handle_error(error, json_requested)
    except Exception:
        # O envelope evita stack trace no contrato público; o diagnóstico interno
        # deve ser registrado por uma camada de logging quando ela existir.
        return handle_error(
            CliError(
                code="INTERNAL_ERROR",
                message="Falha interna.",
                exit_code=EXIT_CODES["INTERNAL"],
            ),
            json_requested,
        )
