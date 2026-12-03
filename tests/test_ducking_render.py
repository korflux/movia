"""Testes da full e da preview com ducking (phase 19, passo 4: A5, A6, A7, A8, A9 e A11).

Fontes geradas pelo FFmpeg num trabalho temporário `tmp-ducking-render-<uuid4>` por teste, removido por `remove_tree`; nada
do projeto é simulado. A voz é sintética: um seno de 220 Hz ligado e desligado por uma expressão do `aevalsrc` (nunca a
fixture `speech.mp3.b64`); a fala que o ducking enxerga vem da análise real (`analyze_audio`) do próprio MP4 gerado. Cada
tom tem uma frequência própria (voz 220 Hz, música 1 kHz, efeito 2 kHz), e o nível de cada um é medido de fora, no MP4
publicado, por projeção sobre o seno e o cosseno da frequência numa janela de 0,25 s (número inteiro de ciclos das três, então
um tom não vaza no outro): é o nível de UMA trilha dentro do mix, sem depender de separar as fontes.

A5 compara o plano, a full, a preview e a revisão de um plano com trilhas `voice`, `music` e `effect`, J com crossfade e `mix`
com os hashes gravados com o código da 2.11.0 (commit `0bb45bb`), antes de o grafo conhecer o ducking, porque nenhum golden
anterior cobre música em `audio_tracks` com `ducking: false`. A curva em si (`_ducking_points`) é conferida em pontos exatos.
"""

from __future__ import annotations

from array import array
from collections.abc import Iterator
from contextlib import contextmanager
import dataclasses
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from uuid import uuid4

from editor.analysis.audio import analyze_audio
from editor.plan.validation import attach_ducking_speech, load_validated_plan
from editor.render.ffmpeg_graph import (
    _ducking_points,
    _track_ducking_points,
    build_ffmpeg_graph,
    build_review_audio_graph,
)
from tests.support import remove_tree, require_tools, without_frame_grid, without_position_retiming
from tests.test_full_render import approve_workflow, run_module
from tests.test_loudness import ebur128_metrics


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_SOURCES = PROJECT_ROOT / "tests" / "fixtures" / "workflow" / "sources"
SAMPLE_RATE = 48_000
SOURCE_SECONDS = 8.0
WINDOW_SECONDS = 0.25
TOLERANCE_DB = 1.0
VOICE_HZ, MUSIC_HZ, EFFECT_HZ = 220, 1000, 2000
REDUCTION_DB = -12.0


def run_ffmpeg(arguments: list[str]) -> bytes:
    """Executa o FFmpeg local e devolve o `stdout`; falha com o `stderr` quando o código de saída não é zero."""

    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", *arguments], capture_output=True, check=False)
    if result.returncode != 0:
        raise AssertionError(result.stderr.decode(errors="replace"))
    return result.stdout


def create_voice(path: Path, gate: str) -> None:
    """Gera um MP4 H.264 160x90 a 25 quadros com a voz sintética: seno de 220 Hz (0,3) ligado onde `gate` vale 1."""

    escaped = gate.replace(",", "\,")  # a vírgula separa filtros no grafo; dentro da expressão ela é escapada
    run_ffmpeg(
        [
            "-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=25:duration={SOURCE_SECONDS:g}",
            "-f", "lavfi",
            "-i", f"aevalsrc=0.3*sin(2*PI*{VOICE_HZ}*t)*({escaped})|0.3*sin(2*PI*{VOICE_HZ}*t)*({escaped}):s={SAMPLE_RATE}:d={SOURCE_SECONDS:g}",
            "-t", f"{SOURCE_SECONDS:g}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-y", str(path),
        ]
    )


def create_tone(path: Path, frequency: int, amplitude: float) -> None:
    """Gera um WAV PCM 16 bits estéreo de 10 s com o seno da frequência e da amplitude dadas."""

    expression = f"{amplitude}*sin(2*PI*{frequency}*t)"
    run_ffmpeg(["-f", "lavfi", "-i", f"aevalsrc={expression}|{expression}:s={SAMPLE_RATE}:d=10", "-c:a", "pcm_s16le", "-y", str(path)])


def pcm_left(path: Path) -> array:
    """Canal esquerdo do áudio do arquivo, decodificado em f32 a 48 kHz."""

    samples = array("f")
    samples.frombytes(run_ffmpeg(["-i", str(path), "-map", "0:a:0", "-ac", "2", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]))
    return samples[0::2]


_BASIS: dict[int, tuple[list[float], list[float]]] = {}


def level_db(samples: array, frequency: int, start_s: float) -> float:
    """Nível em dBFS da componente de `frequency` na janela de 0,25 s que começa em `start_s` (amplitude de pico).

    Projeta a janela sobre `sin` e `cos` da frequência (as três frequências do teste têm número inteiro de ciclos em 0,25 s,
    então não vazam umas nas outras). -200 quando a componente é nula.
    """

    count = int(WINDOW_SECONDS * SAMPLE_RATE)
    if frequency not in _BASIS:
        _BASIS[frequency] = (
            [math.sin(2 * math.pi * frequency * index / SAMPLE_RATE) for index in range(count)],
            [math.cos(2 * math.pi * frequency * index / SAMPLE_RATE) for index in range(count)],
        )
    sines, cosines = _BASIS[frequency]
    first = int(round(start_s * SAMPLE_RATE))
    window = samples[first:first + count]
    sine = sum(value * basis for value, basis in zip(window, sines))
    cosine = sum(value * basis for value, basis in zip(window, cosines))
    amplitude = 2 * math.hypot(sine, cosine) / count
    return 20 * math.log10(amplitude) if amplitude > 0 else -200.0


def plan_document(
    *,
    ducking: object = False,
    voice_in_segment: bool = True,
    effect: bool = False,
    processing: dict[str, object] | None = None,
) -> dict[str, object]:
    """Plano de 8 s: o vídeo `voice` com a voz no segmento (`keep`) ou numa trilha `voice` (segmento `mute`) e a música 1 kHz.

    `effect` acrescenta uma trilha `effect` de 2 kHz sob a fala toda; `ducking` é o valor de `audio_processing.ducking`.
    """

    audio = (
        {"mode": "keep", "tracks": [{"source_id": "voice", "in_s": 0, "out_s": SOURCE_SECONDS, "gain_db": 0}]}
        if voice_in_segment else {"mode": "mute", "tracks": []}
    )
    tracks: list[dict[str, object]] = [{"source_id": "music", "role": "music", "start_s": 0, "end_s": SOURCE_SECONDS, "gain_db": -6}]
    if not voice_in_segment:
        tracks.append({"source_id": "voice", "role": "voice", "start_s": 0, "end_s": SOURCE_SECONDS})
    sources = [
        {"id": "voice", "kind": "video", "path": "sources/voice.mp4"},
        {"id": "music", "kind": "audio", "path": "sources/music.wav"},
    ]
    if effect:
        sources.append({"id": "effect", "kind": "audio", "path": "sources/effect.wav"})
        tracks.append({"source_id": "effect", "role": "effect", "start_s": 0, "end_s": SOURCE_SECONDS, "gain_db": -6})
    audio_processing = {"ducking": ducking, **(processing or {})}
    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": sources,
        "segments": [{"video": {"source_id": "voice", "in_s": 0, "out_s": SOURCE_SECONDS, "fit": "preserve"}, "audio": audio}],
        "cuts": [],
        "layers": [],
        "audio_tracks": tracks,
        "audio_processing": audio_processing,
    }


@contextmanager
def workdir_with(document: dict[str, object], gate: str = "between(mod(t,4),1,3)", effect: bool = False) -> Iterator[Path]:
    """Trabalho temporário com as fontes geradas, a análise de áudio da voz publicada e o plano dado; removido ao sair.

    A voz padrão fala de 1 a 3 s e de 5 a 7 s (`gate`); a análise é a do produto (`analyze_audio`), no formato publicado.
    """

    path = PROJECT_ROOT / f"tmp-ducking-render-{uuid4().hex}"
    (path / "sources").mkdir(parents=True)
    try:
        create_voice(path / "sources" / "voice.mp4", gate)
        create_tone(path / "sources" / "music.wav", MUSIC_HZ, 0.25)
        if effect:
            create_tone(path / "sources" / "effect.wav", EFFECT_HZ, 0.1)
        for directory in ("analysis/audio", "analysis/transcription"):
            (path / directory).mkdir(parents=True, exist_ok=True)
        analyze_audio(path, "voice", path / "sources" / "voice.mp4")
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


def render_cli(workdir: Path, kind: str) -> array:
    """Renderiza `full` (aprovando antes) ou `preview` pela CLI real e devolve o canal esquerdo do MP4 publicado."""

    if kind == "full":
        approve_workflow(workdir)
    result = run_module("render", kind, "--workdir", str(workdir.resolve()), "--json")
    if result.returncode != 0:
        raise AssertionError(f"{kind} não publicada: {result.stderr}\n{result.stdout}")
    return pcm_left(workdir / f"{kind}.mp4")


# --- A5: plano sem ducking igual ao da 2.11.0 --------------------------------------------------------------

# Plano de A5: três segmentos de 1,4 s, J de 0,25 s com crossfade depois do primeiro, L de 0,25 s depois do segundo, `keep` e
# `mix`, e as trilhas `voice` (main), `music` (music-01 em `loop`, com fades) e `effect` (broll-01 com pontos de ganho).
# Hashes (16 primeiros hex do SHA-256) gravados com o código da 2.11.0 (`0bb45bb`, o grafo de áudio ainda sem ducking).
GOLDEN_2_11_0 = {
    "plan_sha256": "28bdfd3684b23e9d",
    "full": "e34a9ab8c71c27cd",
    "preview": "04c4117f39ea90bb",
    "review_audio_0": "7b53ac2e1db2319d",
    "review_audio_1_6": "d6c40e7894378038",
}
GOLDEN_2_11_0_PROCESSED = {"full": "dcb2697be802fb89", "review_audio_1_6": "05a8e7ca7642b014"}
"""Os mesmos grafos com `normalize_loudness`, limiter e ganho estático de -3 dB (`audio_gain_db`), gravados com a 2.11.0."""


def golden_plan() -> dict[str, object]:
    """Plano do A5, com a forma exata em que o golden da 2.11.0 foi gravado."""

    def segment(source_id: str, in_s: float, out_s: float, mode: str = "keep", tracks: list | None = None) -> dict[str, object]:
        return {
            "video": {"source_id": source_id, "in_s": 0, "out_s": 1.4, "fit": "preserve"},
            "audio": {"mode": mode, "tracks": tracks or [{"source_id": source_id, "in_s": in_s, "out_s": out_s, "gain_db": 0}]},
        }

    return {
        "schema_version": 2,
        "profile": {"aspect_ratio": "16:9"},
        "sources": [
            {"id": "main", "kind": "video", "path": "sources/main.mp4"},
            {"id": "broll-01", "kind": "video", "path": "sources/broll.mp4"},
            {"id": "music-01", "kind": "audio", "path": "sources/music.mp3"},
        ],
        "segments": [
            segment("main", 0, 1.4),
            segment("broll-01", 0, 1.9),
            segment(
                "main", 0, 1.4, "mix",
                [
                    {"source_id": "main", "in_s": 0, "out_s": 1.4, "gain_db": 0},
                    {"source_id": "music-01", "in_s": 0, "out_s": 1.4, "gain_db": -6},
                ],
            ),
        ],
        "cuts": [{"after_segment": 1, "type": "j", "duration_s": 0.25, "crossfade": True}, {"after_segment": 2, "type": "l", "duration_s": 0.25}],
        "layers": [],
        "audio_tracks": [
            {"source_id": "main", "role": "voice", "start_s": 0.5, "end_s": 1.5, "in_s": 0.3, "gain_db": -2},
            {"source_id": "music-01", "role": "music", "start_s": 0, "end_s": 4.2, "loop": True, "gain_db": -10, "fade_in_s": 0.3, "fade_out_s": 0.5},
            {
                "source_id": "broll-01", "role": "effect", "start_s": 2.0, "end_s": 2.6, "gain_db": -1,
                "gain_points": [{"t_s": 0, "gain_db": -6}, {"t_s": 0.3, "gain_db": 0}],
            },
        ],
    }


def digest(text: str) -> str:
    """16 primeiros hex do SHA-256 do texto."""

    return hashlib.sha256(text.encode()).hexdigest()[:16]


def graph_digest(graph: object) -> str:
    """Hash do grafo inteiro (filtro, rótulos, entradas e janelas), na mesma forma do golden.

    O filtro entra sem o timestamp refeito no posicionamento do áudio da 2.16.1 (`without_position_retiming`) e sem a grade
    de quadros do plano da 2.25.0 (`without_frame_grid`), as únicas mudanças de texto desde o golden; as amostras são as mesmas (`tests/test_audio_tracks_render.py`).
    """

    legacy = dataclasses.replace(graph, filter_complex=without_position_retiming(without_frame_grid(graph.filter_complex)))  # type: ignore[type-var]
    return digest(json.dumps(dataclasses.asdict(legacy), sort_keys=True, default=str))


@contextmanager
def golden_workdir(document: dict[str, object]) -> Iterator[Path]:
    """Trabalho temporário com as fontes do fixture `workflow` e o plano dado; removido ao sair."""

    path = Path(tempfile.mkdtemp(prefix=f"tmp-ducking-golden-{uuid4().hex[:8]}-", dir=PROJECT_ROOT))
    try:
        shutil.copytree(WORKFLOW_SOURCES, path / "sources", dirs_exist_ok=True)
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        yield path
    finally:
        remove_tree(path)


def golden_measure(workdir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Mede os hashes do plano e dos grafos de `workdir` e os dos grafos com normalização e ganho estático."""

    loaded, validation = load_validated_plan(workdir)
    measured = {
        "plan_sha256": validation["plan_sha256"][:16],
        "full": graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)),
        "preview": graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=640, canvas_height=360, windows=True)),
        "review_audio_0": graph_digest(build_review_audio_graph(loaded, validation, 0.0)),
        "review_audio_1_6": graph_digest(build_review_audio_graph(loaded, validation, 1.6)),
    }
    processed_document = golden_plan()
    processed_document["audio_processing"] = {
        "normalize_loudness": True, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -1}
    }
    (workdir / "plan.json").write_text(json.dumps(processed_document), encoding="utf-8")
    loaded, validation = load_validated_plan(workdir)
    processed = {
        "full": graph_digest(
            build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True, audio_gain_db=-3.0)
        ),
        "review_audio_1_6": graph_digest(build_review_audio_graph(loaded, validation, 1.6, -3.0)),
    }
    return measured, processed


class GoldenTests(unittest.TestCase):
    """A5: sem ducking (ausente ou `false`) o plano, a full, a preview e a revisão são os da 2.11.0."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def test_a5_plano_sem_ducking_tem_hashes_e_grafos_da_2_11_0(self) -> None:
        """A5: sem `audio_processing.ducking` o plano com trilhas voice, music e effect, J com crossfade e mix é o da 2.11.0."""

        with golden_workdir(golden_plan()) as workdir:
            measured, processed = golden_measure(workdir)
        self.assertEqual(measured, GOLDEN_2_11_0)
        self.assertEqual(processed, GOLDEN_2_11_0_PROCESSED)

    def test_a5_ducking_false_explicito_muda_o_hash_do_plano_mas_nao_os_grafos(self) -> None:
        """A5: `ducking: false` escrito no plano muda o documento (e `plan_sha256`), nunca o grafo nem a revisão."""

        document = golden_plan()
        document["audio_processing"] = {"ducking": False}
        with golden_workdir(document) as workdir:
            loaded, validation = load_validated_plan(workdir)
            graphs = {
                "full": graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)),
                "preview": graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=640, canvas_height=360, windows=True)),
                "review_audio_0": graph_digest(build_review_audio_graph(loaded, validation, 0.0)),
                "review_audio_1_6": graph_digest(build_review_audio_graph(loaded, validation, 1.6)),
            }
        self.assertNotEqual(validation["plan_sha256"][:16], GOLDEN_2_11_0["plan_sha256"])
        self.assertEqual(graphs, {key: value for key, value in GOLDEN_2_11_0.items() if key != "plan_sha256"})


# --- Curva e grafo -------------------------------------------------------------------------------------------


class DuckingCurveTests(unittest.TestCase):
    """`_ducking_points`: trapézio da fala isolada, rampas cortadas e continuidade."""

    def assert_points(self, actual: list[tuple[float, float]], expected: list[tuple[float, float]]) -> None:
        """Mesmos pontos, na mesma ordem, a 1e-9."""

        self.assertEqual(len(actual), len(expected), actual)
        for (time_a, level_a), (time_e, level_e) in zip(actual, expected):
            self.assertAlmostEqual(time_a, time_e, places=9)
            self.assertAlmostEqual(level_a, level_e, places=9)

    def test_fala_isolada_e_o_trapezio_de_attack_e_release(self) -> None:
        """Uma fala de 1 a 3 s com -12 dB, 0,1 s e 0,6 s: 0 em 1,0, -12 em 1,1 e até 3,0, 0 em 3,6."""

        self.assert_points(_ducking_points([(1.0, 3.0)], -12.0, 0.1, 0.6), [(1.0, 0.0), (1.1, -12.0), (3.0, -12.0), (3.6, 0.0)])

    def test_fala_curta_demais_corta_a_descida_e_sobe_do_nivel_atingido(self) -> None:
        """Fala de 0,05 s com attack de 0,1 s chega a -6 dB e sobe dali até 0 dB em 0,3 s (release de 0,6 s para 12 dB)."""

        self.assert_points(_ducking_points([(1.0, 1.05)], -12.0, 0.1, 0.6), [(1.0, 0.0), (1.05, -6.0), (1.35, 0.0)])

    def test_pausa_curta_demais_corta_a_subida_e_desce_de_onde_parou(self) -> None:
        """Pausa de 0,3 s com release de 0,6 s sobe a -6 dB e a descida seguinte parte dali, sem degrau."""

        self.assert_points(
            _ducking_points([(1.0, 2.0), (2.3, 3.0)], -12.0, 0.1, 0.6),
            [(1.0, 0.0), (1.1, -12.0), (2.0, -12.0), (2.3, -6.0), (2.35, -12.0), (3.0, -12.0), (3.6, 0.0)],
        )

    def test_fala_encostada_nao_repete_ponto(self) -> None:
        """Duas falas que se tocam em 2,0 s geram um ponto só nele."""

        points = _ducking_points([(1.0, 2.0), (2.0, 3.0)], -12.0, 0.1, 0.6)
        self.assert_points(points, [(1.0, 0.0), (1.1, -12.0), (2.0, -12.0), (3.0, -12.0), (3.6, 0.0)])

    def test_sem_fala_ou_sem_reducao_nao_ha_curva(self) -> None:
        """Sem trechos de fala ou com `reduction_db` 0 a curva é vazia (o grafo não ganha `aeval`)."""

        self.assertEqual(_ducking_points([], -12.0, 0.1, 0.6), [])
        self.assertEqual(_ducking_points([(1.0, 2.0)], 0.0, 0.1, 0.6), [])

    def test_trilha_so_enxerga_a_parte_da_curva_do_seu_intervalo(self) -> None:
        """A curva vai para o relógio da trilha (menos `start_s`) e fica só com o que cruza o intervalo da trilha."""

        curve = _ducking_points([(1.0, 3.0)], -12.0, 0.1, 0.6)
        track = {"start_s": 2.5, "end_s": 4.0}
        kept = _track_ducking_points(curve, track)
        self.assertEqual([round(point["t_s"], 9) for point in kept], [-1.4, 0.5, 1.1])
        self.assertEqual([point["gain_db"] for point in kept], [-12.0, -12.0, 0.0])
        self.assertEqual(_track_ducking_points(curve, {"start_s": 5.0, "end_s": 8.0}), [])
        self.assertEqual(_track_ducking_points(curve, {"start_s": 0.0, "end_s": 0.5}), [])


class DuckingGraphTests(unittest.TestCase):
    """O grafo: só a trilha `music` leva o `aeval` do ducking, e sem a fala carregada o erro é explícito."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def ducking_plan(self) -> dict[str, object]:
        """Plano do fixture com uma trilha de cada papel, sem pontos de ganho, e o ducking padrão."""

        document = golden_plan()
        document["audio_tracks"] = [
            {"source_id": "main", "role": "voice", "start_s": 0.5, "end_s": 1.5, "in_s": 0.3},
            {"source_id": "music-01", "role": "music", "start_s": 0, "end_s": 4.2, "loop": True},
            {"source_id": "broll-01", "role": "effect", "start_s": 2.0, "end_s": 2.6},
        ]
        document["audio_processing"] = {"ducking": {}}
        return document

    def track_part(self, graph: object, label: str) -> str:
        """Trecho do grafo que fecha em `[label]`."""

        return next(part for part in graph.filter_complex.split(";") if part.endswith(f"[{label}]"))  # type: ignore[attr-defined]

    def test_so_a_trilha_music_leva_o_aeval_do_ducking(self) -> None:
        """Voice e effect ficam sem `aeval`; a music ganha a árvore de busca da curva, antes do `amix` global."""

        with golden_workdir(self.ducking_plan()) as workdir:
            loaded, validation = load_validated_plan(workdir)
            validation["_ducking_speech"] = [(0.5, 1.0), (2.0, 2.5)]
            graph = build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)
            review = build_review_audio_graph(loaded, validation, 0.0)
        for built in (graph, review):
            self.assertNotIn("aeval", self.track_part(built, "atrack0"))
            self.assertIn("aeval=val(ch)*pow(10\\,(", self.track_part(built, "atrack1"))
            self.assertNotIn("aeval", self.track_part(built, "atrack2"))
        self.assertLess(graph.filter_complex.index("aeval"), graph.filter_complex.index("aglobalmix"))

    def test_ducking_ligado_sem_fala_carregada_e_erro_explicito(self) -> None:
        """Ducking ligado com música no plano e sem `_ducking_speech` levanta `ValueError`, nunca um render sem ducking."""

        with golden_workdir(self.ducking_plan()) as workdir:
            loaded, validation = load_validated_plan(workdir)
            with self.assertRaises(ValueError):
                build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)
            with self.assertRaises(ValueError):
                build_review_audio_graph(loaded, validation, 0.0)

    def test_ducking_ligado_sem_musica_nao_exige_fala_e_o_grafo_e_o_de_sempre(self) -> None:
        """Sem trilha `music` o ducking não tem o que reduzir: nada é lido e o grafo é o do mesmo plano sem ducking."""

        document = self.ducking_plan()
        document["audio_tracks"] = [track for track in document["audio_tracks"] if track["role"] != "music"]  # type: ignore[union-attr]
        plain = dict(document, audio_processing={"ducking": False})
        with golden_workdir(document) as workdir:
            loaded, validation = load_validated_plan(workdir)
            ducked = graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True))
            (workdir / "plan.json").write_text(json.dumps(plain), encoding="utf-8")
            loaded, validation = load_validated_plan(workdir)
            reference = graph_digest(build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True))
        self.assertEqual(ducked, reference)

    def test_ducking_com_gain_points_soma_as_duas_curvas_no_mesmo_aeval(self) -> None:
        """A trilha `music` com `gain_points` e ducking tem um só `aeval`, com `(pontos)+(ducking)`."""

        document = self.ducking_plan()
        document["audio_tracks"][1]["gain_points"] = [{"t_s": 0, "gain_db": 0}, {"t_s": 1, "gain_db": -3}]  # type: ignore[index]
        with golden_workdir(document) as workdir:
            loaded, validation = load_validated_plan(workdir)
            validation["_ducking_speech"] = [(0.5, 1.0)]
            graph = build_ffmpeg_graph(loaded, validation, canvas_width=1280, canvas_height=720, windows=True)
        part = self.track_part(graph, "atrack1")
        self.assertEqual(part.count("aeval"), 1)
        self.assertIn("/20):c=same", part)
        self.assertRegex(part, r"pow\(10\\,\(\(.*\)\+\(.*\)\)/20\)")


# --- A6 a A9 e A11: o render real ---------------------------------------------------------------------------


class DuckingRenderTests(unittest.TestCase):
    """A full e a preview reais, medidas de fora: a música cai sob a fala e o resto não muda."""

    @classmethod
    def setUpClass(cls) -> None:
        require_tools("ffmpeg", "ffprobe")

    def assert_music_ducked_under_speech(self, samples: array) -> None:
        """A6 e A7: a música cai `REDUCTION_DB` (a 1 dB) dentro das duas falas e volta ao cheio entre elas e nas pontas."""

        full = [level_db(samples, MUSIC_HZ, start) for start in (0.3, 3.8, 7.65)]
        for level in full:
            self.assertAlmostEqual(level, full[0], delta=0.3, msg=f"nível cheio fora da fala: {full}")
        for start in (1.3, 1.9, 2.5, 5.3, 5.9, 6.5):
            self.assertAlmostEqual(level_db(samples, MUSIC_HZ, start), full[0] + REDUCTION_DB, delta=TOLERANCE_DB, msg=f"fala em {start}")

    def test_a6_voz_no_segmento_reduz_a_musica_so_durante_a_fala(self) -> None:
        """A6: com voz sintética no segmento e música em `audio_tracks`, o RMS da música cai 12 dB na fala e fica cheio fora."""

        with workdir_with(plan_document(ducking={})) as workdir:
            self.assert_music_ducked_under_speech(render_cli(workdir, "full"))

    def test_a7_voz_em_trilha_voice_reduz_a_musica_igual(self) -> None:
        """A7: o mesmo com a voz numa trilha `role: voice` e o segmento em `mute`."""

        with workdir_with(plan_document(ducking={}, voice_in_segment=False)) as workdir:
            self.assert_music_ducked_under_speech(render_cli(workdir, "full"))

    def test_a8_attack_e_release_chegam_ao_nivel_no_fim_do_tempo(self) -> None:
        """A8: fala de 1 a 3 s, attack e release de 1 s e -18 dB: reduzida (1 dB) em 2,0 s e cheia (1 dB) em 4,0 s."""

        ducking = {"reduction_db": -18, "attack_s": 1.0, "release_s": 1.0}
        with workdir_with(plan_document(ducking=ducking), gate="between(t,1,3)") as workdir:
            samples = render_cli(workdir, "full")
        full = level_db(samples, MUSIC_HZ, 0.3)
        self.assertAlmostEqual(level_db(samples, MUSIC_HZ, 2.0), full - 18, delta=TOLERANCE_DB)
        self.assertAlmostEqual(level_db(samples, MUSIC_HZ, 4.0), full, delta=TOLERANCE_DB)
        self.assertAlmostEqual(level_db(samples, MUSIC_HZ, 6.0), full, delta=TOLERANCE_DB)

    def test_a9_efeito_e_voz_ficam_iguais_ao_render_sem_ducking(self) -> None:
        """A9: com uma trilha `effect` sob a fala, o nível do efeito e da voz fica a 1 dB do mesmo render sem ducking."""

        with workdir_with(plan_document(ducking={}, effect=True), effect=True) as workdir:
            ducked = render_cli(workdir, "full")
        with workdir_with(plan_document(ducking=False, effect=True), effect=True) as workdir:
            plain = render_cli(workdir, "full")
        for start in (1.3, 1.9, 2.5, 5.3):
            for frequency in (VOICE_HZ, EFFECT_HZ):
                self.assertAlmostEqual(
                    level_db(ducked, frequency, start), level_db(plain, frequency, start), delta=TOLERANCE_DB,
                    msg=f"{frequency} Hz em {start}",
                )
        self.assertLess(level_db(ducked, MUSIC_HZ, 1.9), level_db(plain, MUSIC_HZ, 1.9) - 10, "a música do mesmo render cai")

    def test_preview_tem_o_mesmo_ducking_da_full(self) -> None:
        """A preview usa o grafo de áudio da full: a música também cai 12 dB na fala e fica cheia fora dela."""

        with workdir_with(plan_document(ducking={})) as workdir:
            self.assert_music_ducked_under_speech(render_cli(workdir, "preview"))

    def test_a11_normalizacao_e_ducking_deixam_a_full_a_1_lu_do_alvo(self) -> None:
        """A11: com normalização (alvo -16 LUFS) e ducking, a sonoridade integrada do MP4 fica a até 1 LU do alvo."""

        processing = {"normalize_loudness": True, "target_lufs": -16, "limiter": {"enabled": True, "ceiling_dbfs": -1}}
        with workdir_with(plan_document(ducking={}, processing=processing)) as workdir:
            render_cli(workdir, "full")
            metrics = ebur128_metrics(workdir / "full.mp4")
        self.assertAlmostEqual(metrics["integrated_lufs"], -16.0, delta=1.0)


if __name__ == "__main__":
    unittest.main()
