"""Ganho estático de normalização da timeline, medido em malha fechada (phase 15, decisões 2, 3 e 4).

Responsabilidade: com `audio_processing.normalize_loudness` ligado, o plano declara um alvo de sonoridade integrada
(`target_lufs`); aqui se descobre o ÚNICO ganho em dB, igual para a timeline inteira, que o põe nesse alvo, e se informa a
sonoridade realmente obtida. O `loudnorm` dinâmico que existia antes media o mix por janela e entregava 2,2 a 4,4 LU
abaixo do alvo no episódio de referência (S04E44), então o alvo agora é um ganho estático (`volume` antes do limiter,
`ffmpeg_graph._audio_processing_filters`) calculado medindo o resultado de verdade.

Fluxo da malha (`solve_gain`, sem FFmpeg, é a regra pura; `measure_gain` liga ela ao FFmpeg):
1. mede o áudio do plano num ganho inicial (a cadeia inteira: mix, limiter se houver, AAC);
2. corrige o ganho pelo delta medido até o alvo, no máximo `MAX_CORRECTIONS` vezes depois da primeira medição, usando a
   inclinação observada entre as duas últimas medições (a resposta do limiter ao ganho é côncava: perto do platô a
   correção pelo delta puro subestimaria);
3. devolve a melhor medição, nunca um ganho que não foi medido: a sonoridade informada é a do ganho aplicado.

Velocidade (2026-11-27): o mix (`build_review_audio_graph(processed=False)`: fontes, janelas, `aeval` dos pontos e do
ducking, `amix`) é gravado UMA vez em PCM float (`render_mix`), e toda passada lê esse arquivo e aplica só o ganho e o
limiter (`ffmpeg_graph.audio_processing_graph`), com o mesmo PCM do grafo inteiro, byte a byte
(`tests/test_loudness.py`, `RecordedMixTests`). O ganho inicial do passo 1 sai de uma estimativa: a mesma `solve_gain` sobre
`measure_mix`, que mede o PCM sem codificar AAC (o encoder é a parte cara). Num plano sintético de 10 min com limiter e
trilha de pontos, a medição caiu de 111 s (4 passadas do AAC a partir de 0 dB) para 55 s (1 passada do AAC). A estimativa
nunca vira resultado. Desde 2026-11-29, com limiter a estimativa parte do mix medido antes do limiter e dispensa o pico
real (ver `measure_gain`), e nenhuma malha mede duas vezes o mesmo ganho (`solve_gain`).

Medição: o áudio do plano (o mix gravado mais o ganho e o limiter, a mesma cadeia da full e da preview) é codificado em AAC
192k, como na full, e o AAC é medido a 192 kHz com `ebur128=peak=true` (pico real entre amostras). O pico vem do AAC e não do PCM
porque o encoder acrescenta 1,4 a 2,6 dB de pico sobre o PCM que recebe (phase 10), e sem limiter nada no grafo o contém.
Com limiter a margem de 4 dB (`ffmpeg_graph.LIMITER_MARGIN_DB`) não basta com o limiter muito empurrado: no S04E44, alvo -9
LUFS e teto -2,5 dBFS, o ganho de +30 dB deu pico real de -1,5 dBFS no AAC, 1 dB acima do teto (excesso de 5 dB sobre o
`alimiter`). Por isso a malha confere o pico do AAC nos dois casos, contra o teto do limiter ou contra
`NO_LIMITER_PEAK_CEILING_DBFS`, e só devolve ganho de pico válido.

Registro (D5): o ganho medido custa minutos num episódio inteiro, então ele fica em `.tmp/.review-cache` (`<chave>.gain`),
com a chave do áudio contínuo da revisão (`live.review_audio_key`: grafo de áudio sem o ganho, fontes, alvo e teto),
dono do mesmo cache e da mesma prova de propriedade das janelas (`ui/review.py`: marcador, manifesto, identidade, sem link
nem alias de fonte), sujeito ao teto, à pressão de disco e ao `ui clean`. Quem lê é a full, a preview e a revisão, e o
mesmo valor entra nos quatro grafos. Valor lido do disco passa por `decode_gain` (número finito entre -30 e +30 dB):
adulterado é recusado e o ganho é recalculado, nunca vira filtro. `measure_timeline` é o caminho da CLI (full e preview, com
o cache como melhoria: falha ao ler ou gravar só significa medir de novo ou usar o valor em memória); a interface mede
pelo próprio gerenciador (`ui/review.py`), pelas vagas de FFmpeg da sessão.

Alvo inalcançável (D3): sem limiter o ganho é limitado para o pico real do MP4 ficar em
`NO_LIMITER_PEAK_CEILING_DBFS` ou abaixo, e com limiter a sonoridade tem platô; nos dois casos sai o melhor resultado, com
`within_tolerance=False` (o aviso do envelope), sem falhar.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
from typing import Any

from .. import dependencies, process
from ..analysis.audio import _parse_ebur128_report
from ..contracts import CliError, EXIT_CODES
from ..workdir import FullLayout, PreviewLayout
from .ffmpeg_graph import (
    AUDIO_GAIN_MAX_DB,
    AUDIO_GAIN_MIN_DB,
    FfmpegGraph,
    MIXED_AUDIO_RATE_HZ,
    _number,
    audio_processing_graph,
    batched_audio_inputs,
    build_review_audio_graph,
    validated_audio_gain_db,
)
from .preview import (
    FULL_AUDIO_BITRATE,
    _build_ffmpeg_arguments,
    _cleanup_filter_script,
    _cleanup_staging,
    _create_filter_script,
    _create_staging_file,
    _error,
)


TOLERANCE_LU = 1.0
"""Distância máxima, em LU, entre a sonoridade integrada obtida e o alvo para o resultado valer como no alvo (D4)."""

MAX_CORRECTIONS = 3
"""Correções pelo delta medido depois da primeira medição (D3): no máximo 4 medições por cálculo."""

CONVERGED_LU = 0.3
"""A malha para antes do limite de correções quando o resultado já está a até este delta do alvo (e o pico, ok)."""

NO_LIMITER_PEAK_CEILING_DBFS = -1.0
"""Pico real máximo do MP4 sem limiter (D2): o ganho estático é limitado para o AAC não passar daqui."""

PEAK_AIM_MARGIN_DB = 0.15
"""Folga com que a malha mira o teto de pico sem limiter, para o AAC medido ficar igual ou abaixo dele."""

SILENT_LUFS = -70.0
"""Sonoridade integrada igual ou abaixo disto é silêncio para o ebur128 (porta absoluta): não há ganho que a leve ao alvo."""

MIN_SLOPE = 0.25
"""Piso da inclinação (LU por dB) usada na correção: o platô do limiter tem inclinação perto de zero e dividiria o
delta por quase nada, disparando o ganho."""

MIN_STEP_DB = 0.05
"""Correção menor que isto não muda o resultado medido e encerra a malha."""

GAIN_DECIMALS = 2
"""Casas do ganho aplicado: o ganho medido e o do filtro são o mesmo número, estável como valor de cache."""

SOURCE_NOT_MEASURABLE_MESSAGE = "Não foi possível medir a sonoridade da montagem."


@dataclass(frozen=True)
class Measurement:
    """Uma medição do áudio codificado da timeline com `gain_db` aplicado antes do limiter."""

    gain_db: float
    integrated_lufs: float
    true_peak_dbfs: float


@dataclass(frozen=True)
class LoudnessGain:
    """Resultado da malha: o ganho a aplicar e o que a medição dele mostrou.

    `integrated_lufs` e `true_peak_dbfs` são os do `gain_db` aplicado (medidos, não estimados). `within_tolerance` é
    falso quando o alvo não foi alcançado a até `TOLERANCE_LU` (ou, sem limiter, quando o pico passou do teto).
    `measurements` conta as medições feitas (1 a `1 + MAX_CORRECTIONS`).
    """

    gain_db: float
    integrated_lufs: float
    true_peak_dbfs: float
    target_lufs: float
    within_tolerance: bool
    measurements: int

    def envelope(self) -> dict[str, Any]:
        """Campo `data.audio.loudness` do envelope de `render full`: só existe com a normalização ligada (D4)."""

        field: dict[str, Any] = {
            "target_lufs": self.target_lufs,
            "integrated_lufs": round(self.integrated_lufs, 1),
            "true_peak_dbfs": round(self.true_peak_dbfs, 1),
            "gain_db": self.gain_db,
            "tolerance_lu": TOLERANCE_LU,
            "within_tolerance": self.within_tolerance,
        }
        if not self.within_tolerance:
            field["warning"] = "integrated_lufs_outside_tolerance"
        return field


def _next_gain(
    samples: list[Measurement],
    target_lufs: float,
    peak_ceiling_dbfs: float | None,
    peak_follows_gain: bool,
) -> float | None:
    """Próximo ganho a medir, ou `None` quando a malha não tem mais para onde andar.

    Usa a inclinação observada entre as duas últimas medições (1 na primeira correção: abaixo do limiter o ganho soma dB a
    dB). Sem limiter, o pico acompanha o ganho 1:1 e limita o próximo ganho a `PEAK_AIM_MARGIN_DB` abaixo do teto. Parar
    quando a sonoridade deixou de responder ao ganho é o platô do limiter: subir mais só distorceria sem aproximar do alvo.
    """

    last = samples[-1]
    slope = 1.0
    if len(samples) >= 2:
        previous = samples[-2]
        step = last.gain_db - previous.gain_db
        if abs(step) >= MIN_STEP_DB:
            response = (last.integrated_lufs - previous.integrated_lufs) / step
            if step > 0 and response < 0.05 and last.integrated_lufs < target_lufs:
                return None
            slope = min(1.0, max(MIN_SLOPE, response))
    candidate = last.gain_db + (target_lufs - last.integrated_lufs) / slope
    # Sem limiter o pico acompanha o ganho 1:1 e limita o ganho desde já; com limiter o pico fica preso pelo `alimiter` e só
    # entra na conta quando o AAC já passou do teto (o excesso do AAC cresce com o ganho empurrado).
    if peak_ceiling_dbfs is not None and (peak_follows_gain or last.true_peak_dbfs > peak_ceiling_dbfs):
        candidate = min(candidate, last.gain_db + (peak_ceiling_dbfs - PEAK_AIM_MARGIN_DB - last.true_peak_dbfs))
    candidate = round(min(AUDIO_GAIN_MAX_DB, max(AUDIO_GAIN_MIN_DB, candidate)), GAIN_DECIMALS)
    return None if abs(candidate - last.gain_db) < MIN_STEP_DB else candidate


def solve_gain(
    measure: Callable[[float], tuple[float, float]],
    *,
    target_lufs: float,
    peak_ceiling_dbfs: float | None,
    peak_follows_gain: bool = True,
    initial_gain_db: float = 0.0,
) -> LoudnessGain:
    """Malha fechada: acha o ganho estático que leva a sonoridade integrada ao alvo, medindo o resultado.

    `initial_gain_db` é o ganho da primeira medição (0 dB por padrão). `measure_gain` passa a estimativa feita no PCM, que
    costuma já cair dentro de `CONVERGED_LU` e encerrar a malha do AAC na primeira passada.

    `measure(gain_db)` devolve `(sonoridade integrada em LUFS, pico real em dBFS)` do áudio codificado com esse ganho.
    `peak_ceiling_dbfs` é o teto de pico real do AAC que o resultado respeita: o do limiter do plano com limiter e
    `NO_LIMITER_PEAK_CEILING_DBFS` sem ele (`None` só desliga a conferência, o que os testes da regra usam). O pico acompanha
    o ganho 1:1 sem limiter (`peak_follows_gain=True`, o padrão: o pico limita o ganho antes de passar do teto) e fica preso
    pelo limiter com ele (`False`: o pico só limita o ganho quando já passou do teto). Faz no máximo
    `1 + MAX_CORRECTIONS` medições, nunca duas vezes o mesmo ganho, e devolve a melhor delas: entre as de pico válido, a mais perto do alvo (empate em 0,1 LU
    fica com o menor ganho, que limita menos); se nenhuma tem pico válido, a de menor pico.
    """

    samples: list[Measurement] = []
    gain = validated_audio_gain_db(initial_gain_db)
    for index in range(1 + MAX_CORRECTIONS):
        integrated, peak = measure(gain)
        samples.append(Measurement(gain, integrated, peak))
        if integrated <= SILENT_LUFS:
            break
        peak_ok = peak_ceiling_dbfs is None or peak <= peak_ceiling_dbfs
        if peak_ok and abs(integrated - target_lufs) <= CONVERGED_LU:
            break
        if index == MAX_CORRECTIONS:
            break
        next_gain = _next_gain(samples, target_lufs, peak_ceiling_dbfs, peak_follows_gain)
        # A medição é determinística (mesmo mix, mesmo grafo, mesmo encoder): um ganho já medido daria o mesmo par e não
        # traria informação nova, só gastaria uma passada (a malha sem limiter oscilava entre dois ganhos).
        if next_gain is None or any(sample.gain_db == next_gain for sample in samples):
            break
        gain = next_gain

    valid = [
        sample for sample in samples if peak_ceiling_dbfs is None or sample.true_peak_dbfs <= peak_ceiling_dbfs
    ]
    if valid:
        best = min(valid, key=lambda sample: (round(abs(sample.integrated_lufs - target_lufs), 1), sample.gain_db))
    else:
        best = min(samples, key=lambda sample: sample.true_peak_dbfs)
    within = (
        bool(valid)
        and best.integrated_lufs > SILENT_LUFS
        and abs(best.integrated_lufs - target_lufs) <= TOLERANCE_LU
    )
    return LoudnessGain(
        gain_db=best.gain_db,
        integrated_lufs=best.integrated_lufs,
        true_peak_dbfs=best.true_peak_dbfs,
        target_lufs=target_lufs,
        within_tolerance=within,
        measurements=len(samples),
    )


Runner = Callable[[list[str], float], str]
"""Executa uma passada do FFmpeg (argumentos sem o executável, duração da timeline em segundos) e devolve o `stderr`.

A CLI usa `_run_ffmpeg`; a interface passa um runner que roda cada passada numa vaga de FFmpeg da sessão (`ProcessSlots`),
para a medição respeitar o limite de processos e o encerramento por `ui stop`."""


def _run_ffmpeg(arguments: list[str], duration_seconds: float) -> str:
    """Executa uma passada de medição e devolve o `stderr`; falha, timeout ou ausência viram erro seguro."""

    timeout_seconds = max(60.0, min(14_400.0, duration_seconds * 8 + 30))
    try:
        result = process.run_tool("ffmpeg", arguments, timeout_seconds=timeout_seconds)
    except process.ProcessExecutionError as error:
        if error.missing:
            raise _error(
                "DEPENDENCY_MISSING", "FFmpeg não está disponível localmente.", EXIT_CODES["DEPENDENCY"]
            ) from error
        raise _error("RENDER_FAILED", SOURCE_NOT_MEASURABLE_MESSAGE, EXIT_CODES["OPERATION"]) from error
    if result.returncode != 0:
        raise _error("RENDER_FAILED", SOURCE_NOT_MEASURABLE_MESSAGE, EXIT_CODES["OPERATION"])
    return result.stderr


MIX_PCM_CODEC = "pcm_f32le"
"""Formato do mix gravado uma vez por medição: o `amix` entrega float de 32 bits, então o PCM volta idêntico ao grafo."""


def _mix_arguments(
    graph: FfmpegGraph,
    source_records: Any,
    staging: Path,
    filter_script: Path,
    duration_seconds: float,
) -> list[str]:
    """Comando que grava o mix do plano, antes do ganho e do limiter, em PCM float (`MIX_PCM_CODEC`) num WAV temporário.

    As entradas (`-ss`/`-t` das janelas de decode, `-i`) vêm de `_build_ffmpeg_arguments`, a mesma função da full e da
    preview, cortadas antes do filtro como `live.live_arguments` faz. `-rf64 auto` deixa o WAV passar de 4 GiB (cerca de
    3 h de estéreo float a 48 kHz) sem truncar.
    """

    full_command = _build_ffmpeg_arguments(
        graph,
        source_records,
        staging,
        filter_script=filter_script,
        duration_seconds=duration_seconds,
        frame_rate=None,
        audio_bitrate=FULL_AUDIO_BITRATE,
    )
    filter_option = dependencies.ffmpeg_filter_option()
    inputs = full_command[: full_command.index(filter_option)]
    return [
        *inputs,
        filter_option,
        str(filter_script),
        "-map",
        f"[{graph.audio_label}]",
        "-vn",
        "-map_metadata",
        "-1",
        "-c:a",
        MIX_PCM_CODEC,
        "-t",
        _number(duration_seconds),
        "-f",
        "wav",
        "-rf64",
        "auto",
        "-y",
        str(staging),
    ]


def _processing_arguments(
    mix: Path, validation: Mapping[str, Any], gain_db: float | None, *, measured: bool, true_peak: bool = True
) -> list[str]:
    """Entrada (o mix gravado) e o grafo do ganho e do limiter do plano, até o `-map` da saída, inclusive.

    `measured=True` acrescenta `ebur128` na saída do limiter (com `peak=true`, salvo `true_peak=False`) e sobe o `loglevel`
    para `info`, onde sai o relatório (`measure_mix`); `False` deixa a saída do limiter pronta para o encoder
    (`measure_encoded_audio`). O grafo tem só
    números formatados por `_number`, então vai pela linha de comando, sem script. Toda passada da medição leva `-vn`, como
    a gravação do mix: é a marca que separa a medição do render (`tests/test_gpu_accel.py`, contagem da revisão).
    """

    graph, label = audio_processing_graph(validation["audio_processing"], gain_db)
    if measured:
        peak = "peak=true:" if true_peak else ""
        graph = f"{graph};[{label}]ebur128={peak}framelog=quiet[ameasured]"
        label = "ameasured"
    return [
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "info" if measured else "error",
        "-i",
        str(mix),
        "-filter_complex",
        graph,
        "-map",
        f"[{label}]",
        "-vn",
    ]


def render_mix(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    layout: PreviewLayout | FullLayout,
    runner: Runner | None = None,
) -> Path | None:
    """Grava o mix da timeline (`build_review_audio_graph(processed=False)`) num WAV de `.tmp`; `None` sem áudio audível.

    É a única passada que decodifica as fontes e roda o mix (janelas, `aeval` dos pontos e do ducking, `amix`): as
    medições da malha leem este arquivo. Quem chama apaga o arquivo devolvido (`_cleanup_staging`); em falha ele sai aqui.
    ponytail: o WAV ocupa cerca de 23 MB por minuto de estéreo em `.tmp` durante a medição e fica órfão se o processo
    morrer no meio; limpar órfãos `.loudness-mix-*` se isso aparecer no uso.
    """

    # Executa o mix em blocos (`batched_audio_inputs`): mesmo PCM, só com menos quadros no leque de ramos.
    graph = batched_audio_inputs(build_review_audio_graph(document, validation, 0.0, processed=False))
    if graph.audio_label is None:
        return None
    run = runner or _run_ffmpeg
    duration = float(validation["timeline"]["duration_seconds"])
    staging: Path | None = None
    filter_script: Path | None = None
    try:
        staging = _create_staging_file(layout, "loudness-mix", ".wav")
        filter_script = _create_filter_script(layout, graph, "loudness")
        run(_mix_arguments(graph, validation["sources"], staging, filter_script, duration), duration)
    except BaseException:
        _cleanup_staging(staging)
        raise
    finally:
        _cleanup_filter_script(filter_script)
    return staging


PEAK_NOT_MEASURED = -math.inf
"""Pico da estimativa medida sem `peak=true` (`measure_mix(true_peak=False)`): só serve à malha com o teto desligado."""


def _parse_report(report: str, *, true_peak: bool = True) -> tuple[float, float]:
    """`(LUFS integrada, pico real dBFS)` do relatório do `ebur128`; relatório ilegível vira erro seguro.

    Com `true_peak=False` o pico não foi medido e vale `PEAK_NOT_MEASURED`.
    """

    try:
        metrics = _parse_ebur128_report(report, true_peak=true_peak)
    except CliError as error:
        raise _error("RENDER_FAILED", SOURCE_NOT_MEASURABLE_MESSAGE, EXIT_CODES["OPERATION"]) from error
    return metrics["integrated_lufs"], metrics.get("true_peak_dbfs", PEAK_NOT_MEASURED)


def measure_mix(
    validation: Mapping[str, Any],
    mix: Path,
    gain_db: float,
    runner: Runner | None = None,
    *,
    true_peak: bool = True,
) -> tuple[float, float]:
    """Estimativa barata: `(LUFS, pico real)` do mix gravado com ganho e limiter, medido no PCM, sem codificar AAC.

    Uma passada, sem arquivo de saída. Serve para a malha chegar perto do alvo antes de gastar AAC (o encoder é a parte
    cara: cerca de 2 a 3 s por minuto de áudio com o limiter); o valor nunca vira resultado, que é sempre medido no AAC
    (`measure_encoded_audio`), porque o encoder acrescenta pico e muda um pouco a sonoridade. `true_peak=False` dispensa
    o pico real (cerca de metade do custo da passada) e devolve `PEAK_NOT_MEASURED` no lugar dele.
    """

    run = runner or _run_ffmpeg
    duration = float(validation["timeline"]["duration_seconds"])
    arguments = _processing_arguments(mix, validation, gain_db, measured=True, true_peak=true_peak)
    return _parse_report(run([*arguments, "-f", "null", os.devnull], duration), true_peak=true_peak)


def encoded_audio_arguments(
    validation: Mapping[str, Any], mix: Path, gain_db: float | None, destination: Path
) -> list[str]:
    """Comando que leva o mix gravado (`render_mix`) ao áudio entregue: ganho, limiter do plano e AAC 192k em MP4.

    Fonte única do áudio codificado: a medição em malha fechada (`measure_encoded_audio`) e a full em trechos
    (`render/chunks.py`, que junta este arquivo ao vídeo sem recodificar) usam o mesmo comando, então a sonoridade medida
    é a do áudio publicado. `gain_db` `None` (sem normalização) deixa só o limiter do plano.
    """

    duration = float(validation["timeline"]["duration_seconds"])
    return [
        *_processing_arguments(mix, validation, gain_db, measured=False),
        "-map_metadata",
        "-1",
        "-c:a",
        "aac",
        "-b:a",
        FULL_AUDIO_BITRATE,
        "-ar",
        str(MIXED_AUDIO_RATE_HZ),
        "-t",
        _number(duration),
        "-f",
        "mp4",
        "-y",
        str(destination),
    ]


def measure_encoded_audio(
    validation: Mapping[str, Any],
    layout: PreviewLayout | FullLayout,
    mix: Path,
    gain_db: float,
    runner: Runner | None = None,
) -> tuple[float, float]:
    """Mede `(LUFS integrada, pico real dBFS)` do áudio da timeline com `gain_db`, codificado em AAC como na full.

    Duas passadas em `.tmp` do trabalho, ambas sem shell e com argumentos estruturados: (1) o mix gravado (`render_mix`)
    passa pelo ganho e pelo limiter do plano (`audio_processing_graph`, a mesma cadeia da full) e vira AAC 192k; (2) esse
    AAC passa por `aresample=192000,ebur128=peak=true`, que dá a sonoridade integrada e o pico real entre amostras. O AAC
    temporário sai em qualquer desfecho. `runner` troca só quem executa o FFmpeg (padrão `_run_ffmpeg`).
    """

    run = runner or _run_ffmpeg
    duration = float(validation["timeline"]["duration_seconds"])
    staging: Path | None = None
    try:
        staging = _create_staging_file(layout, "loudness")
        run(encoded_audio_arguments(validation, mix, gain_db, staging), duration)
        report = run(
            [
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "info",
                "-i",
                str(staging),
                "-map",
                "0:a:0",
                "-af",
                f"aresample={192_000},ebur128=peak=true:framelog=quiet",
                "-f",
                "null",
                os.devnull,
            ],
            duration,
        )
    finally:
        _cleanup_staging(staging)
    return _parse_report(report)


def measure_gain(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    layout: PreviewLayout | FullLayout,
    runner: Runner | None = None,
    *,
    resume: Mapping[float, tuple[float, float]] | None = None,
    on_measure: Callable[[list[Measurement]], None] | None = None,
    on_estimate: Callable[[float], None] | None = None,
) -> LoudnessGain | None:
    """Mede o ganho estático do plano (sem cache), ou devolve `None` quando não há o que normalizar.

    `None` sem `normalize_loudness` (o grafo e o envelope ficam os da 2.6.0) e com a timeline sem áudio audível. A malha
    persegue o alvo sob o teto de pico real do AAC: o `ceiling_dbfs` do limiter, quando ligado, ou
    `NO_LIMITER_PEAK_CEILING_DBFS`.

    Etapas, para gastar AAC só onde ele decide o resultado:
    1. `render_mix` grava o mix uma vez (a única leitura das fontes);
    2. `solve_gain` sobre `measure_mix` (PCM, sem AAC) acha a estimativa, com a mesma regra. Sem limiter ela usa o mesmo
       teto (o pico acompanha o ganho e decide o resultado). Com limiter ela parte do ganho que leva o mix antes do
       limiter ao alvo (uma passada sem limiter, a mais barata) e mede sem pico real nem teto: o `alimiter` segura o pico
       do PCM em `teto - LIMITER_MARGIN_DB`, então ele nunca limitava a estimativa, e quem confere o pico do AAC é a
       etapa 3;
    3. `solve_gain` sobre `measure_encoded_audio` (AAC, o resultado) parte da estimativa; o ganho devolvido e
       `measurements` são só os das passadas do AAC.

    Retomada (erro B, phase 19): `resume` traz as passadas do AAC de uma medição interrompida da mesma chave (`gain_db` ->
    `(LUFS, pico)`, de `decode_partial`, na ordem em que foram medidas). A malha é determinística: a primeira passada
    guardada é o ponto de partida (dispensa a estimativa), e o resto do caminho responde com o que já foi medido onde o
    ganho coincide, sem rodar o FFmpeg; o mix só é gravado se faltar alguma passada. `on_measure` recebe a lista de
    passadas do AAC (as retomadas e as novas, em ordem) a cada passada nova, para o chamador guardá-las.

    Ganho provisório (UI-04, 2.23.0): `on_estimate` recebe o ganho de partida da malha do AAC (a estimativa no PCM, ou a
    primeira passada guardada na retomada) assim que ele existe, antes de qualquer passada do AAC. A revisão toca com ele
    enquanto o AAC confirma; ele nunca é o resultado, que continua sendo o ganho medido no AAC devolvido aqui.
    """

    processing = validation["audio_processing"]
    if not bool(processing.get("normalize_loudness", False)):
        return None
    limiter = processing.get("limiter", {})
    limiter_on = isinstance(limiter, Mapping) and bool(limiter.get("enabled", False))
    target_lufs = float(processing.get("target_lufs", -16))
    peak_ceiling = float(limiter.get("ceiling_dbfs", -1)) if limiter_on else NO_LIMITER_PEAK_CEILING_DBFS

    mix: Path | None = None
    audible = True
    done: list[Measurement] = []

    def recorded() -> Path | None:
        """O mix gravado, feito na primeira passada que precisa dele; `None` quando a timeline não tem áudio audível."""
        nonlocal mix, audible
        if mix is None and audible:
            mix = render_mix(document, validation, layout, runner)
            audible = mix is not None
        return mix

    def estimate(gain_db: float) -> tuple[float, float]:
        """Passada barata no PCM (`measure_mix`); silêncio sem áudio audível, o que encerra a malha."""
        source = recorded()
        return (SILENT_LUFS, SILENT_LUFS) if source is None else measure_mix(validation, source, gain_db, runner)

    def measure(gain_db: float) -> tuple[float, float]:
        """Passada do AAC, ou a guardada de uma medição interrompida com o mesmo ganho."""
        known = (resume or {}).get(gain_db)
        if known is not None:
            done.append(Measurement(gain_db, known[0], known[1]))
            return known
        source = recorded()
        if source is None:
            return SILENT_LUFS, SILENT_LUFS
        result = measure_encoded_audio(validation, layout, source, gain_db, runner)
        done.append(Measurement(gain_db, result[0], result[1]))
        if on_measure is not None:
            on_measure(list(done))
        return result

    rule = {"target_lufs": target_lufs, "peak_ceiling_dbfs": peak_ceiling, "peak_follows_gain": not limiter_on}

    def estimated_start() -> float:
        """Ganho inicial da malha do AAC: a estimativa no PCM (etapa 2)."""
        if not limiter_on:
            return solve_gain(estimate, **rule).gain_db
        source = recorded()
        if source is None:
            return 0.0
        unlimited = {**validation, "audio_processing": {**processing, "limiter": {"enabled": False}}}
        mix_lufs, _ = measure_mix(unlimited, source, 0.0, runner, true_peak=False)
        first = 0.0 if mix_lufs <= SILENT_LUFS else target_lufs - mix_lufs
        first = round(min(AUDIO_GAIN_MAX_DB, max(AUDIO_GAIN_MIN_DB, first)), GAIN_DECIMALS)

        def limited(gain_db: float) -> tuple[float, float]:
            """Estimativa com limiter, sem pico real (o teto está desligado nesta malha)."""
            return measure_mix(validation, source, gain_db, runner, true_peak=False)

        return solve_gain(limited, initial_gain_db=first, **{**rule, "peak_ceiling_dbfs": None}).gain_db

    try:
        start = next(iter(resume)) if resume else estimated_start()
        if audible and on_estimate is not None:
            on_estimate(validated_audio_gain_db(start))
        solved = solve_gain(measure, initial_gain_db=start, **rule) if audible else None
    finally:
        _cleanup_staging(mix)
    return solved if audible else None


# --- Registro do ganho no cache da revisão (D5) ------------------------------------------------------------------

GAIN_FILE_VERSION = 1
GAIN_FILE_MAX_BYTES = 1024
"""Tamanho máximo do `.gain` lido do disco: o conteúdo legítimo tem cerca de 200 bytes."""
_GAIN_FIELDS = frozenset(
    {"version", "gain_db", "integrated_lufs", "true_peak_dbfs", "target_lufs", "within_tolerance", "measurements"}
)


def encode_gain(gain: LoudnessGain) -> bytes:
    """Conteúdo do `.gain` (JSON UTF-8, chaves ordenadas): o ganho aplicado e o que a medição dele mostrou."""

    return json.dumps(
        {
            "version": GAIN_FILE_VERSION,
            "gain_db": gain.gain_db,
            "integrated_lufs": gain.integrated_lufs,
            "true_peak_dbfs": gain.true_peak_dbfs,
            "target_lufs": gain.target_lufs,
            "within_tolerance": gain.within_tolerance,
            "measurements": gain.measurements,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def encode_partial(samples: Sequence[Measurement]) -> bytes:
    """Conteúdo do `.gain` de uma medição em curso: as passadas já medidas, sem ganho final.

    Tem o mesmo nome e a mesma chave do `.gain` final, mas outros campos (`partial`, `samples`), então `decode_gain` o
    recusa como ganho e nada o serve como final: até a malha terminar a revisão só toca com a estimativa em memória
    (UI-04), e o áudio persistido, a full e a preview esperam o ganho final. Cabe em
    `GAIN_FILE_MAX_BYTES` (no máximo `1 + MAX_CORRECTIONS` passadas).
    """

    return json.dumps(
        {
            "version": GAIN_FILE_VERSION,
            "partial": True,
            "samples": [
                {"gain_db": item.gain_db, "integrated_lufs": item.integrated_lufs, "true_peak_dbfs": item.true_peak_dbfs}
                for item in samples
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def decode_partial(data: bytes) -> dict[float, tuple[float, float]] | None:
    """Lê o `.gain` parcial (`encode_partial`) como `{ganho: (LUFS, pico)}`, ou `None` se não é um parcial válido.

    Mesma porta de `decode_gain` (tamanho, tipo e faixa exatos; nunca levanta): o valor vem do disco e só vira atalho de
    medição quando todas as passadas são válidas.
    """

    if len(data) > GAIN_FILE_MAX_BYTES:
        return None
    try:
        record = json.loads(data.decode("utf-8"))
        if (not isinstance(record, dict) or set(record) != {"version", "partial", "samples"}
                or record["version"] != GAIN_FILE_VERSION or record["partial"] is not True):
            return None
        raw = record["samples"]
        if not isinstance(raw, list) or not 1 <= len(raw) <= 1 + MAX_CORRECTIONS:
            return None
        samples: dict[float, tuple[float, float]] = {}
        for item in raw:
            if not isinstance(item, dict) or set(item) != {"gain_db", "integrated_lufs", "true_peak_dbfs"}:
                return None
            samples[validated_audio_gain_db(item["gain_db"])] = (
                _finite_between(item["integrated_lufs"], -200.0, 20.0),
                _finite_between(item["true_peak_dbfs"], -200.0, 20.0),
            )
        return samples
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return None


def _finite_between(value: object, low: float, high: float) -> float:
    """Número real (nem booleano) finito entre `low` e `high`, ou `ValueError`."""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("número inválido")
    if not low <= value <= high:
        raise ValueError("número fora da faixa")
    return float(value)


def decode_gain(data: bytes) -> LoudnessGain | None:
    """Lê um `.gain` e devolve o ganho, ou `None` se o conteúdo não é um registro válido (nunca levanta).

    É a porta do valor que vem do disco: o ganho passa por `validated_audio_gain_db` (finito, de -30 a +30 dB), e os
    demais campos têm faixa e tipo exatos. Conteúdo adulterado, truncado, grande demais ou de outra versão vira `None`, e
    o chamador recalcula o ganho em vez de usar o valor.
    """

    if len(data) > GAIN_FILE_MAX_BYTES:
        return None
    try:
        record = json.loads(data.decode("utf-8"))
        if not isinstance(record, dict) or set(record) != _GAIN_FIELDS or record["version"] != GAIN_FILE_VERSION:
            return None
        within = record["within_tolerance"]
        measurements = record["measurements"]
        if type(within) is not bool or type(measurements) is not int or not 1 <= measurements <= 1 + MAX_CORRECTIONS:
            return None
        return LoudnessGain(
            gain_db=validated_audio_gain_db(record["gain_db"]),
            integrated_lufs=_finite_between(record["integrated_lufs"], -200.0, 20.0),
            true_peak_dbfs=_finite_between(record["true_peak_dbfs"], -200.0, 20.0),
            target_lufs=_finite_between(record["target_lufs"], -70.0, 0.0),
            within_tolerance=within,
            measurements=measurements,
        )
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return None


def gain_key(document: Mapping[str, Any], validation: Mapping[str, Any], root: Path) -> str | None:
    """Chave do ganho no cache: a do áudio contínuo da revisão, ou `None` sem normalização ou sem áudio audível.

    O ganho é função do grafo de áudio sem o ganho, das fontes (identidade), do alvo e do teto, que são exatamente o que
    `live.review_audio_key` já resume (o alvo entra pelo `normalize_target_lufs`); o áudio persistido tem a mesma chave
    porque o ganho que ele leva é função dela. Mudar alvo, teto ou mix muda a chave e o ganho é medido de novo (A7).
    `live` importa este módulo, então a importação é tardia.
    """

    if not bool(validation["audio_processing"].get("normalize_loudness", False)):
        return None
    from . import live

    return live.review_audio_key(root, document, validation)


def measure_timeline(
    document: Mapping[str, Any],
    validation: Mapping[str, Any],
    layout: PreviewLayout | FullLayout,
) -> LoudnessGain | None:
    """Ganho do plano para a full e a preview da CLI: o do cache da revisão, se válido, senão medido e registrado.

    `None` sem normalização ou sem áudio audível. Com o ganho no cache (provado próprio e válido, `decode_gain`) devolve-o
    sem medir; senão mede (`measure_gain`) e o grava. Falha de leitura ou de gravação do cache nunca falha o comando:
    leitura falha é cache vazio, e gravação que falha (inclusive disco cheio sem nada descartável, A26) deixa o valor
    medido valendo em memória, sem derivado gravado. Esta função é da CLI; a interface mede pelas vagas da sessão.

    O cache pertence a `ui/review.py` (marcador, manifesto, prova de propriedade, descarte): é a única ponta em que
    `render/` consulta `ui/`, por importação tardia, para não duplicar nem divergir da prova de propriedade do cache.
    ponytail: mover as primitivas de posse do cache para um módulo neutro se outra camada de render precisar delas.
    """

    key = gain_key(document, validation, layout.root)
    if key is None:
        return None
    from ..ui import review as cache

    try:
        payload = cache.gain_cache_load(layout.root, key)
    except (CliError, OSError):
        payload = None
    cached = None if payload is None else decode_gain(payload)
    if cached is not None:
        return cached
    measured = measure_gain(document, validation, layout)
    if measured is not None:
        try:
            cache.gain_cache_store(layout.root, key, encode_gain(measured))
        except (CliError, OSError):
            pass
    return measured
